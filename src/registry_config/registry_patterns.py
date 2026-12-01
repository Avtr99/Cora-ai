"""Registry pattern configuration.

Carbon-registry patterns used by the router (KB keywords), document loaders
(metadata extraction), the query rewriter (acronym expansion), and the
structured-query detector (row entities). Thin aggregation layer
re-exporting ``RegistryPattern`` and ``REGISTRY_PATTERNS`` — definitions
live in:

  ``_registries``  — credit-issuing registries (``is_registry=True``)
  ``_governance``  — governance / standard bodies
  ``_categories``  — topic classifiers

To add one: append a pattern to ``_registries.py`` (credit-issuing) or
``_governance.py``, set ``row_entity`` when the default is wrong, and run
``pytest tests/test_metadata_extractor.py``.
"""

import json
import logging
import re
from functools import lru_cache
from typing import List, Optional

from ..config import get_settings

# Re-export the dataclass so consumers don't need to know about _common.
from ._common import RegistryPattern

# Import the three pattern lists.
from ._registries import REGISTRY_PATTERNS as _registries
from ._governance import GOVERNANCE_PATTERNS as _governance
from ._categories import CATEGORY_PATTERNS as _categories

logger = logging.getLogger(__name__)

# Aggregate list — registries first (highest priority for tie-breaks),
# then governance bodies, then topic categories.
REGISTRY_PATTERNS: List[RegistryPattern] = _registries + _governance + _categories


def _load_custom_registry_patterns(path: Optional[str]) -> List[RegistryPattern]:
    """Load extra registry patterns from a JSON file.

    The JSON file should contain a list of objects with the same fields as
    ``RegistryPattern``. Only recognized fields are accepted; unknown keys
    are ignored so the dataclass stays forward-compatible.
    """
    if not path:
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, list):
            logger.warning("CUSTOM_REGISTRY_PATTERNS file must contain a JSON list")
            return []
        allowed = set(RegistryPattern.__dataclass_fields__)
        patterns = [
            RegistryPattern(**{k: v for k, v in item.items() if k in allowed})
            for item in data
            if isinstance(item, dict)
        ]
        logger.info("Loaded %d custom registry patterns from %s", len(patterns), path)
        return patterns
    except FileNotFoundError:
        logger.warning("CUSTOM_REGISTRY_PATTERNS file not found: %s", path)
        return []
    except Exception as e:
        logger.warning("Failed to load CUSTOM_REGISTRY_PATTERNS: %s", e)
        return []


@lru_cache(maxsize=8)
def _load_merged_registry_patterns(
    custom_path: Optional[str],
) -> tuple[RegistryPattern, ...]:
    """Load the built-in patterns and the custom patterns for one path."""
    custom = _load_custom_registry_patterns(custom_path)
    return tuple(REGISTRY_PATTERNS) + tuple(custom)


def get_merged_registry_patterns() -> List[RegistryPattern]:
    """Return built-in VCM patterns merged with optional custom patterns."""
    try:
        custom_path = get_settings().CUSTOM_REGISTRY_PATTERNS
    except Exception:
        custom_path = None
    return list(_load_merged_registry_patterns(custom_path))


_registry_cache_epoch: int = 0


def get_registry_cache_epoch() -> int:
    """Monotonic counter bumped on ``clear_registry_cache()`` so downstream caches invalidate."""
    return _registry_cache_epoch


@lru_cache(maxsize=8)
def _get_document_code_pattern(patterns: tuple[str, ...]) -> re.Pattern:
    """Compile the document-code pattern for a registry-pattern snapshot."""
    if not patterns:
        return re.compile(r"(?!)", re.IGNORECASE)
    return re.compile(
        "|".join(f"(?:{pattern})" for pattern in patterns),
        re.IGNORECASE,
    )


@lru_cache(maxsize=8)
def _compiled_code_pattern_for_path(custom_path: Optional[str]) -> tuple[re.Pattern, bool]:
    """Compile and cache ``(pattern, all_single_group)`` for ``custom_path``."""
    patterns = tuple(sorted({
        pattern
        for registry_pattern in _load_merged_registry_patterns(custom_path)
        for pattern in registry_pattern.id_patterns
    }))
    all_single_group = all(re.compile(p).groups <= 1 for p in patterns)
    return _get_document_code_pattern(patterns), all_single_group


# Combined document-code pattern derived from every registry's id_patterns.
# This is the single source of truth for "what is a document code" across
# ingestion, retrieval boosting, and structured-query detection.
DOCUMENT_CODE_PATTERN = _compiled_code_pattern_for_path(None)[0]


def clear_registry_cache() -> None:
    """Drop cached registry and document-code patterns."""
    global DOCUMENT_CODE_PATTERN, _registry_cache_epoch

    _registry_cache_epoch += 1
    _load_merged_registry_patterns.cache_clear()
    _get_document_code_pattern.cache_clear()
    _compiled_code_pattern_for_path.cache_clear()
    try:
        custom_path = get_settings().CUSTOM_REGISTRY_PATTERNS
    except Exception:
        custom_path = None
    DOCUMENT_CODE_PATTERN = _compiled_code_pattern_for_path(custom_path)[0]


__all__ = [
    "RegistryPattern",
    "REGISTRY_PATTERNS",
    "get_merged_registry_patterns",
    "get_registry_cache_epoch",
    "clear_registry_cache",
    "DOCUMENT_CODE_PATTERN",
    "find_document_codes",
]


def find_document_codes(text: str) -> List[str]:
    """Return all document-code matches found in ``text``.

    Capturing groups inside each registry's id_pattern are preferred to the
    full match, so trailing punctuation (e.g. the underscore in ``123G_``)
    is stripped automatically. Falls back to the full match if the pattern
    has no capture group.
    """
    if not text:
        return []
    try:
        custom_path = get_settings().CUSTOM_REGISTRY_PATTERNS
    except Exception:
        custom_path = None
    pattern, all_single_group = _compiled_code_pattern_for_path(custom_path)
    if all_single_group:
        return [
            match.group(match.lastindex) if match.lastindex else match.group(0)
            for match in pattern.finditer(text)
        ]
    return [
        next((g for g in match.groups() if g is not None), match.group(0))
        for match in pattern.finditer(text)
    ]
