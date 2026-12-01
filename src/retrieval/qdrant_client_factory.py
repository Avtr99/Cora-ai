"""Shared Qdrant client factory with optional gRPC transport."""

from __future__ import annotations

from typing import Optional

from ..config import get_settings


def create_qdrant_client(
    *,
    url: Optional[str] = None,
    timeout: Optional[int] = None,
):
    """Construct a configured ``QdrantClient``.

    Imports ``QdrantClient`` dynamically so unit tests patching
    ``qdrant_client.QdrantClient`` intercept all call sites uniformly.
    Skips the synchronous startup ``GET /`` version-check roundtrip via
    ``check_compatibility=False`` and honors ``QDRANT_PREFER_GRPC``.
    """
    from qdrant_client import QdrantClient

    settings = get_settings()
    resolved_url = url if url is not None else settings.QDRANT_URL
    if not resolved_url:
        raise ValueError("QDRANT_URL is required")
    resolved_timeout = (
        timeout if timeout is not None else int(getattr(settings, "QDRANT_TIMEOUT", 120))
    )
    prefer_grpc = bool(getattr(settings, "QDRANT_PREFER_GRPC", False))
    grpc_port = int(getattr(settings, "QDRANT_GRPC_PORT", 6334))
    return QdrantClient(
        url=resolved_url,
        timeout=resolved_timeout,
        prefer_grpc=prefer_grpc,
        grpc_port=grpc_port,
        check_compatibility=False,
    )
