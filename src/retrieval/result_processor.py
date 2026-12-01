"""
Result post-processing for retrieval.

Handles formatting LangChain Documents into the dict shape expected by
the orchestrator, Voyage reranking, source diversification, and
registry-specific document-code boosting.
"""

import logging
import os
import re
from typing import Any, Dict, List, Optional

import grpc
from qdrant_client.common.client_exceptions import QdrantException
from qdrant_client.http.exceptions import ResponseHandlingException, UnexpectedResponse

from ..registry_config.registry_patterns import find_document_codes

logger = logging.getLogger(__name__)

# Separators used to split document codes from descriptive filename titles.
FILENAME_SEPARATOR_RE = re.compile(r"[-_.\s]+")


def format_results(docs_with_scores: List) -> Dict[str, Any]:
    """Format LangChain (Document, score) tuples into the orchestrator's result dict.

    Scores are clamped to [0, 1] and distance is computed as ``1 - score``.
    """
    ids = []
    documents = []
    metadatas = []
    distances = []
    scores = []

    for i, (doc, score) in enumerate(docs_with_scores):
        ids.append(doc.metadata.get("id", f"doc_{i}"))
        documents.append(doc.page_content)
        metadatas.append(doc.metadata)
        clamped_score = min(max(score, 0.0), 1.0)
        distances.append(1 - clamped_score)
        scores.append(clamped_score)

    return {
        "ids": ids,
        "documents": documents,
        "metadatas": metadatas,
        "distances": distances,
        "scores": scores,
    }


def empty_result() -> Dict[str, Any]:
    """Return an empty result structure matching format_results output."""
    return {
        "ids": [],
        "documents": [],
        "metadatas": [],
        "distances": [],
        "scores": [],
    }


#: Failures a caller can reasonably retry or degrade around: the vector store
#: is unreachable, slow, or returned an error response. Anything outside this
#: tuple is a bug or a misconfiguration and must propagate.
RETRIEVAL_FALLBACK_EXCEPTIONS = (
    ConnectionError,
    TimeoutError,
    QdrantException,
    ResponseHandlingException,
    UnexpectedResponse,
    grpc.RpcError,
)


def rerank_results(
    reranker,
    query: str,
    docs_with_scores: List,
    top_k: int,
) -> Dict[str, Any]:
    """Rerank results using a pluggable reranker.

    Falls back to dense scores (via format_results) if reranking fails or
    ``reranker`` is ``None`` (RERANK_PROVIDER=none).
    """
    if reranker is None:
        return format_results(docs_with_scores[:top_k])

    try:
        doc_texts = [doc.page_content for doc, _ in docs_with_scores]

        ranked = reranker.rerank(
            query=query,
            documents=doc_texts,
            top_k=top_k,
        )

        ids = []
        documents = []
        metadatas = []
        distances = []
        scores = []

        for original_index, relevance_score in ranked:
            original_doc, _ = docs_with_scores[original_index]
            ids.append(original_doc.metadata.get("id", f"doc_{original_index}"))
            documents.append(original_doc.page_content)
            metadatas.append(original_doc.metadata)
            clamped_score = min(max(relevance_score, 0.0), 1.0)
            distances.append(1 - clamped_score)
            scores.append(clamped_score)

        logger.debug("Reranking completed: %d results", len(documents))

        return {
            "ids": ids,
            "documents": documents,
            "metadatas": metadatas,
            "distances": distances,
            "scores": scores,
        }

    except Exception as e:
        logger.warning("Reranking failed, using dense scores: %s", e)
        return format_results(docs_with_scores[:top_k])


def _build_query_code_matcher(query_codes: set[str]) -> Optional[re.Pattern]:
    """Compile a targeted matcher for only the document codes present in the query."""
    # Allow flexible hyphen/space separators inside queried codes (e.g. "VCS 12"
    # matching "VCS-12") and non-alphanumeric boundaries so "123G_" and
    # "VM0048-Reducing.pdf" match identically to find_document_codes().
    parts = [
        part
        for code in sorted(query_codes, key=len, reverse=True)
        if code
        and (part := r"[-\s]?".join(re.escape(tok) for tok in re.split(r"[-\s]+", code) if tok))
    ]
    if not parts:
        return None
    return re.compile(
        r"(?<![A-Za-z0-9])(?:" + "|".join(parts) + r")(?![A-Za-z0-9])",
        re.IGNORECASE,
    )


def _chunk_matches_query_codes(
    doc_text: str,
    source: str,
    meta: Dict[str, Any],
    query_codes: set[str],
    matcher: Optional[re.Pattern],
    match_cache: Optional[Dict[tuple[int, str], bool]] = None,
) -> bool:
    """True when a chunk's metadata, source name, or text contains any query code."""
    indexed = meta.get("methodology_codes") if meta else None
    if isinstance(indexed, (list, tuple, set, frozenset)) and (
        query_codes & {str(c).upper() for c in indexed if c}
    ):
        return True
    if matcher is None:
        return False
    cache_key = (id(doc_text), source)
    if match_cache is not None and cache_key in match_cache:
        return match_cache[cache_key]
    matched = bool(
        (source and matcher.search(source))
        or (doc_text and matcher.search(doc_text))
    )
    if match_cache is not None:
        match_cache[cache_key] = matched
    return matched


def diversify_by_source(
    results: Dict[str, Any],
    max_per_source: int,
    query: str,
    *,
    _query_codes: Optional[set[str]] = None,
    _matcher: Optional[re.Pattern] = None,
    _match_cache: Optional[Dict[tuple[int, str], bool]] = None,
) -> Dict[str, Any]:
    """Cap chunks per source to prevent single-source dominance.

    Applied after reranking but before document-code boosting.
    Document-code-matched chunks bypass the cap so that targeted
    queries retain all relevant chunks from the correct source.
    """
    documents = results.get("documents", [])
    if not documents:
        return results

    query_codes = (
        _query_codes
        if _query_codes is not None
        else {m.upper() for m in find_document_codes(query)}
    )
    matcher = (
        _matcher
        if _matcher is not None
        else (_build_query_code_matcher(query_codes) if query_codes else None)
    )

    source_counts: Dict[str, int] = {}
    keep_indices: List[int] = []

    for i in range(len(documents)):
        meta = results["metadatas"][i] if i < len(results.get("metadatas", [])) else {}
        meta_dict = meta or {}
        source = meta_dict.get("source", "") or meta_dict.get("file_name", "") or meta_dict.get("original_filename", "") or "unknown"

        # Document-code-matched chunks bypass the per-source cap
        bypassed = bool(
            query_codes
            and matcher is not None
            and _chunk_matches_query_codes(
                documents[i], source, meta_dict, query_codes, matcher, _match_cache
            )
        )

        current_count = source_counts.get(source, 0)
        if bypassed or current_count < max_per_source:
            keep_indices.append(i)
            source_counts[source] = current_count + 1

    if len(keep_indices) == len(documents):
        return results  # nothing filtered

    dropped = len(documents) - len(keep_indices)
    logger.debug(
        "Source diversification: kept %d/%d chunks (dropped %d, max_per_source=%d)",
        len(keep_indices), len(documents), dropped, max_per_source,
    )

    return {
        key: [vals[i] for i in keep_indices if i < len(vals)]
        for key, vals in results.items()
    }


def boost_document_code_matches(
    results: Dict[str, Any],
    query: str,
    *,
    _query_codes: Optional[set[str]] = None,
    _matcher: Optional[re.Pattern] = None,
    _match_cache: Optional[Dict[tuple[int, str], bool]] = None,
) -> Dict[str, Any]:
    """Prioritize the primary document when a query references a specific code.

    Two problems this method solves:

    1) Score saturation: Voyage rerank scores at the top are routinely
       clamped at 1.0, so a flat additive boost is a no-op. We therefore
       use a *priority tier*.
    2) Primary-source surfacing: when the user asks about VM0048, the
       actual VM0048 specification (e.g. VM0048.md) must lead — not a
       review, database, or commentary that merely mentions VM0048.
       The same principle applies to policies, projects, standards, etc.

    Tiers (higher tier sorts first; ties broken by base rerank score):
      tier 3: source filename (without extension) IS the queried code.
              This is the unambiguous primary document.
      tier 2: document_id matches a query code and doc_type corresponds
              (methodology/policy/project/standard). A related record
              about the code, but not the primary file itself.
      tier 1: any other chunk whose text/source mentions a query code.
              (legacy +0.3 boost for relevance signalling.)
      tier 0: no code match (untouched score)
    """
    query_codes = (
        _query_codes
        if _query_codes is not None
        else {match.upper() for match in find_document_codes(query)}
    )

    if not query_codes or not results.get("documents"):
        return results

    matcher = _matcher if _matcher is not None else _build_query_code_matcher(query_codes)
    code_tokens_map = {
        code: FILENAME_SEPARATOR_RE.split(code.upper())
        for code in query_codes
        if code
    }

    def _filename_is_code(source_path: str, code: str) -> bool:
        """True when the basename without extension starts with the code.

        File names in the KB are long, hyphenated titles like
        ``VM0048-Reducing-Emissions-...v1.0.pdf``. The leading document code
        may itself contain hyphens (e.g. ``AMS-III.D`` or ``CDM-AM0010``),
        so we compare the leading token sequence against the code instead of
        splitting on the first separator.
        """
        if not source_path or not code:
            return False
        base = os.path.basename(source_path)
        name, _ = os.path.splitext(base)
        code_tokens = code_tokens_map.get(code) or FILENAME_SEPARATOR_RE.split(code.upper())
        name_tokens = FILENAME_SEPARATOR_RE.split(name.upper())
        if len(name_tokens) < len(code_tokens):
            return False
        return code_tokens == name_tokens[:len(code_tokens)]

    ranked: List[tuple] = []  # (index, tier, score)
    for i, doc in enumerate(results["documents"]):
        base_score = results["scores"][i] if "scores" in results else (1 - results["distances"][i])

        metadata = results["metadatas"][i] or {}
        source = metadata.get("source", "") or metadata.get("file_name", "") or metadata.get("original_filename", "") or ""
        doc_type = (metadata.get("doc_type") or "").lower()
        document_id = (metadata.get("document_id") or "").upper()

        has_match = (
            (bool(document_id) and document_id in query_codes)
            or _chunk_matches_query_codes(
                doc, source, metadata, query_codes, matcher, _match_cache
            )
        )
        if not has_match:
            ranked.append((i, 0, base_score))
            continue

        # Tier 3: the source filename IS the queried code (e.g. VM0048.md).
        if any(_filename_is_code(source, code) for code in query_codes):
            ranked.append((i, 3, min(base_score + 0.5, 1.0)))
            continue

        # Tier 2: a typed record whose document_id matches the code.
        is_typed_match = (
            doc_type in ("methodology", "policy", "project", "standard")
            and document_id in query_codes
        )
        if is_typed_match:
            ranked.append((i, 2, min(base_score + 0.3, 1.0)))
            continue

        # Tier 1: mentions the code but is not the primary document.
        ranked.append((i, 1, min(base_score + 0.2, 1.0)))

    ranked.sort(key=lambda r: (r[1], r[2]), reverse=True)
    sorted_indices = [idx for idx, _, _ in ranked]

    return {
        "ids": [results["ids"][i] for i in sorted_indices],
        "documents": [results["documents"][i] for i in sorted_indices],
        "metadatas": [results["metadatas"][i] for i in sorted_indices],
        "distances": [results["distances"][i] for i in sorted_indices],
        "scores": [score for _, _, score in ranked],
    }


def apply_post_processing(
    results: Dict[str, Any],
    query: str,
    max_per_source: int,
) -> Dict[str, Any]:
    """Apply source diversification and document code boosting in sequence."""
    query_codes = {m.upper() for m in find_document_codes(query)}
    if not query_codes:
        if max_per_source > 0:
            return diversify_by_source(results, max_per_source, query, _query_codes=set())
        return results
    matcher = _build_query_code_matcher(query_codes)
    match_cache: Dict[tuple[int, str], bool] = {}
    if max_per_source > 0:
        results = diversify_by_source(
            results,
            max_per_source,
            query,
            _query_codes=query_codes,
            _matcher=matcher,
            _match_cache=match_cache,
        )
    return boost_document_code_matches(
        results,
        query,
        _query_codes=query_codes,
        _matcher=matcher,
        _match_cache=match_cache,
    )
