"""
Cheap, no-LLM grounding metrics for RAG answer quality.

These heuristics compute token-level overlap between answer text and
retrieved source text.  They are useful as:
  - A fast pre-filter before expensive LLM validation
  - A CI/CD quality gate
  - A lightweight metric in the eval pipeline

Adapted from GuidelineCopilot's grounding_overlap_score with enhancements
for the VCM domain (methodology code awareness, n-gram overlap).
"""

from __future__ import annotations

import re
from typing import Any, Dict, Sequence

# Minimum keyword length to consider for overlap (filters out "a", "is", etc.)
_MIN_KEYWORD_LEN = 4

# Regex for extracting simple alphabetic keywords
_KEYWORD_RE = re.compile(r"[a-zA-Z]{%d,}" % _MIN_KEYWORD_LEN)
_ALPHA_WORD_RE = re.compile(r"[a-zA-Z]+")

# Regex for VCM methodology codes (VM0007, VMD0049, ACM0003, etc.)
_METHODOLOGY_CODE_RE = re.compile(
    r"\b(VM\d{4}|VMD\d{4}|ACM\d{4}|AMS-[IVX]+\.[A-Z]|CDM-[A-Z]+|AR-\d+|GS-\d+)\b",
    re.IGNORECASE,
)

# Common English stop words to exclude from keyword matching
_STOP_WORDS: frozenset[str] = frozenset(
    {
        "about", "above", "after", "again", "also", "been", "before", "below",
        "between", "both", "could", "each", "every", "from", "have", "here",
        "into", "just", "more", "most", "must", "need", "other", "over",
        "same", "should", "some", "such", "than", "that", "these", "this",
        "those", "through", "under", "very", "what", "when", "where", "which",
        "while", "will", "with", "would", "your",
    }
)


def _keyword_overlap_from_words(
    answer_words: list[str],
    evidence_words: list[str],
) -> float:
    answer_terms = [
        t for t in dict.fromkeys(w for w in answer_words if len(w) >= _MIN_KEYWORD_LEN)
        if t not in _STOP_WORDS
    ]
    if not answer_terms or not evidence_words:
        return 0.0
    evidence_tokens = set(evidence_words)
    return sum(1 for t in answer_terms if t in evidence_tokens) / len(answer_terms)


def _ngram_overlap_from_words(
    answer_words: list[str],
    evidence_words: list[str],
    n: int = 2,
) -> float:
    if len(answer_words) < n or len(evidence_words) < n:
        return 0.0
    answer_ngrams = {" ".join(answer_words[i : i + n]) for i in range(len(answer_words) - n + 1)}
    if not answer_ngrams:
        return 0.0
    evidence_ngrams = {" ".join(evidence_words[i : i + n]) for i in range(len(evidence_words) - n + 1)}
    return sum(1 for ng in answer_ngrams if ng in evidence_ngrams) / len(answer_ngrams)


def grounding_overlap_score(
    answer: str,
    citations: Sequence[Dict[str, Any]],
    snippet_key: str = "snippet",
) -> float:
    """
    Cheap faithfulness heuristic: compute token-overlap ratio between
    answer keywords and concatenated citation snippets.

    Returns a float in [0.0, 1.0].  Higher means more answer content
    is traceable to retrieved evidence.

    Args:
        answer: Generated answer text.
        citations: Sequence of citation dicts, each containing a snippet.
        snippet_key: Key in each citation dict holding the text snippet.

    Example:
        >>> grounding_overlap_score(
        ...     "VM0007 is a REDD+ methodology framework.",
        ...     [{"snippet": "VM0007 REDD+ Methodology Framework for jurisdictional programs"}]
        ... )
        0.8  # 4 of 5 meaningful keywords found in evidence
    """
    if not answer or not citations:
        return 0.0
    evidence_text = " ".join((c.get(snippet_key) or "") for c in citations).lower()
    if not evidence_text.strip():
        return 0.0
    return _keyword_overlap_from_words(
        _ALPHA_WORD_RE.findall(answer.lower()),
        _ALPHA_WORD_RE.findall(evidence_text),
    )


def methodology_grounding_score(
    answer: str,
    citations: Sequence[Dict[str, Any]],
    snippet_key: str = "snippet",
) -> float:
    """
    Check whether methodology codes mentioned in the answer appear in
    the retrieved evidence.  This is a stricter, domain-specific check
    because methodology codes are high-stakes factual claims.

    Returns 1.0 if all codes are grounded, 0.0 if none, or a ratio.
    Returns 1.0 trivially if the answer mentions no methodology codes
    (nothing to validate).
    """
    if not answer:
        return 0.0

    answer_codes = {m.upper() for m in _METHODOLOGY_CODE_RE.findall(answer)}
    if not answer_codes:
        return 1.0  # no codes to validate → pass

    if not citations:
        return 0.0

    evidence_text = " ".join((c.get(snippet_key) or "") for c in citations).upper()
    if not evidence_text.strip():
        return 0.0

    return sum(1 for code in answer_codes if code in evidence_text) / len(answer_codes)


def ngram_overlap_score(
    answer: str,
    citations: Sequence[Dict[str, Any]],
    snippet_key: str = "snippet",
    n: int = 2,
) -> float:
    """
    Compute n-gram overlap between answer and evidence.  More robust
    than single-keyword overlap because it captures phrase-level grounding.

    Returns a float in [0.0, 1.0].
    """
    if not answer or not citations:
        return 0.0

    evidence_text = " ".join((c.get(snippet_key) or "") for c in citations).lower()
    if not evidence_text.strip():
        return 0.0

    return _ngram_overlap_from_words(
        _ALPHA_WORD_RE.findall(answer.lower()),
        _ALPHA_WORD_RE.findall(evidence_text),
        n=n,
    )


def composite_grounding_score(
    answer: str,
    citations: Sequence[Dict[str, Any]],
    snippet_key: str = "snippet",
) -> Dict[str, float]:
    """
    Compute all grounding metrics and return a composite summary.

    Returns dict with:
      - keyword_overlap: grounding_overlap_score result
      - methodology_grounding: methodology_grounding_score result
      - bigram_overlap: ngram_overlap_score (n=2) result
      - composite: weighted average

    Weighting strategy:
      - When methodology codes exist in answer: 0.4 kw + 0.3 meth + 0.3 bi
      - When no methodology codes: methodology_grounding trivially returns 1.0
        (nothing to validate), so redistribute its weight to the actual
        grounding signals: 0.55 kw + 0.0 meth + 0.45 bi
    """
    if not answer:
        return {
            "keyword_overlap": 0.0,
            "methodology_grounding": 0.0,
            "bigram_overlap": 0.0,
            "composite": 0.0,
        }

    answer_codes = {m.upper() for m in _METHODOLOGY_CODE_RE.findall(answer)}
    has_codes = bool(answer_codes)
    evidence_raw = " ".join((c.get(snippet_key) or "") for c in citations) if citations else ""

    if not evidence_raw.strip():
        meth = 0.0 if has_codes else 1.0
        return {
            "keyword_overlap": 0.0,
            "methodology_grounding": round(meth, 4),
            "bigram_overlap": 0.0,
            "composite": round(0.3 * meth if has_codes else 0.0, 4),
        }

    answer_words = _ALPHA_WORD_RE.findall(answer.lower())
    evidence_words = _ALPHA_WORD_RE.findall(evidence_raw.lower())

    kw = _keyword_overlap_from_words(answer_words, evidence_words)
    bi = _ngram_overlap_from_words(answer_words, evidence_words, n=2)
    if has_codes:
        evidence_upper = evidence_raw.upper()
        meth = sum(1 for code in answer_codes if code in evidence_upper) / len(answer_codes)
        composite = 0.4 * kw + 0.3 * meth + 0.3 * bi
    else:
        meth = 1.0
        composite = 0.55 * kw + 0.45 * bi

    return {
        "keyword_overlap": round(kw, 4),
        "methodology_grounding": round(meth, 4),
        "bigram_overlap": round(bi, 4),
        "composite": round(composite, 4),
    }
