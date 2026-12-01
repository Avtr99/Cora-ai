"""Full configuration status route."""

from typing import Optional, List
from fastapi import APIRouter
from pydantic import BaseModel, Field

from ...config import get_settings
from ...query_processing.llm_factory import (
    get_llm_settings,
    is_llm_configured,
)
from .helpers import embedding_has_api_key, reranker_has_api_key

router = APIRouter()


class ProviderStatus(BaseModel):
    """Status of a single provider."""
    provider: str = Field(..., description="Provider name (e.g. 'gemini', 'voyage', 'none')")
    has_api_key: bool = Field(False, description="Whether the required API key is set")
    model: Optional[str] = Field(None, description="Configured model name")
    is_configured: bool = Field(..., description="Whether this provider is ready to use")
    warning: Optional[str] = Field(None, description="Warning message if misconfigured")


class ConfigStatusResponse(BaseModel):
    """Full configuration status with validation warnings."""
    ready: bool = Field(..., description="True if all required providers are configured and compatible")
    llm: ProviderStatus = Field(..., description="LLM provider status")
    embeddings: ProviderStatus = Field(..., description="Embedding provider status")
    reranker: ProviderStatus = Field(..., description="Reranker provider status")
    search: ProviderStatus = Field(..., description="Web search provider status")
    qdrant: Optional[dict] = Field(None, description="Qdrant collection info (if reachable)")
    warnings: List[str] = Field(default_factory=list, description="All validation warnings")
    chat_ready: bool = Field(..., description="True when the chat can answer grounded questions: LLM is configured and either the KB has documents or web search is enabled")
    kb_ready: bool = Field(..., description="True when the Qdrant knowledge base has indexed documents")
    search_ready: bool = Field(..., description="True when a web search provider other than 'none' is configured")
    corpus_revision: int = Field(0, description="Monotonically increasing counter bumped on each ingestion batch. Folded into the query cache key so reingestion invalidates stale answers.")
    config_revision: int = Field(0, description="Monotonically increasing counter bumped on every embedding/reranker/LLM model change. Folded into the query cache key so model swaps invalidate stale answers.")
    config_version: int = Field(0, description="Monotonically increasing counter bumped on every Settings UI save. Returned on query responses and folded into the query cache key so cached responses do not serve a stale stamp.")
    config_version_updated_at: Optional[str] = Field(None, description="Timestamp of the last config_version bump (ISO 8601, if available).")


@router.get("/status", response_model=ConfigStatusResponse)
async def get_config_status() -> ConfigStatusResponse:
    """Get full configuration status with validation warnings.

    Checks all providers (LLM, embeddings, reranker, search) and verifies
    that the configured embedding dimension matches the Qdrant collection
    vector size (if the collection exists).
    """
    settings = get_settings()
    warnings: List[str] = []

    # --- LLM ---
    llm_settings = get_llm_settings()
    llm_configured = is_llm_configured()
    llm_warning = None
    if not llm_configured:
        llm_warning = "No LLM provider configured. Set up via /setup or .env."
        warnings.append(llm_warning)

    # Determine LLM API key presence
    llm_has_key = llm_settings["api_key"] is not None
    if llm_settings["provider"] == "openai_compatible":
        # Ollama doesn't need a key — check base_url for localhost:11434
        base_url = llm_settings.get("base_url") or ""
        if "localhost:11434" in base_url or "127.0.0.1:11434" in base_url:
            llm_has_key = True  # Ollama — no key needed

    llm_status = ProviderStatus(
        provider=llm_settings["provider"] or "unset",
        has_api_key=llm_has_key,
        model=llm_settings["model_main"],
        is_configured=llm_configured,
        warning=llm_warning,
    )

    # --- Embeddings ---
    emb_provider = settings.EMBEDDING_PROVIDER.lower()
    emb_warning = None

    emb_has_key = embedding_has_api_key(settings)

    emb_configured = emb_has_key
    if not emb_has_key:
        emb_warning = f"Embedding provider '{emb_provider}' requires an API key. Set it in .env."
        warnings.append(emb_warning)

    emb_status = ProviderStatus(
        provider=emb_provider,
        has_api_key=emb_has_key,
        model=settings.EMBEDDING_MODEL,
        is_configured=emb_configured,
        warning=emb_warning,
    )

    # --- Reranker ---
    rerank_provider = settings.RERANK_PROVIDER.lower()
    rerank_warning = None

    rerank_has_key = reranker_has_api_key(settings)

    if rerank_provider == "none":
        rerank_configured = True
    elif rerank_provider in ("voyage", "cohere"):
        rerank_configured = rerank_has_key
    else:
        rerank_configured = False
        rerank_warning = f"Unknown reranker provider '{rerank_provider}'. Use voyage, cohere, or none."
        warnings.append(rerank_warning)

    if rerank_provider in ("voyage", "cohere") and not rerank_has_key:
        rerank_warning = f"Reranker provider '{rerank_provider}' requires an API key. Set RERANK_PROVIDER=none to disable."
        warnings.append(rerank_warning)

    rerank_status = ProviderStatus(
        provider=rerank_provider,
        has_api_key=rerank_has_key,
        model=settings.RERANK_MODEL if rerank_provider != "none" else None,
        is_configured=rerank_configured,
        warning=rerank_warning,
    )

    # --- Search ---
    search_provider = settings.SEARCH_PROVIDER.lower()
    search_has_key = False
    search_warning = None

    if search_provider == "none":
        search_has_key = True
        search_configured = True
    elif search_provider == "tavily":
        search_has_key = bool(settings.TAVILY_API_KEY)
        search_configured = search_has_key
        if not search_has_key:
            search_warning = "Search provider 'tavily' requires TAVILY_API_KEY. Set SEARCH_PROVIDER=none to disable."
            warnings.append(search_warning)
    else:
        search_configured = False
        search_warning = f"Unknown search provider '{search_provider}'. Use tavily or none."
        warnings.append(search_warning)

    search_status = ProviderStatus(
        provider=search_provider,
        has_api_key=search_has_key,
        model=None,
        is_configured=search_configured,
        warning=search_warning,
    )

    # --- Qdrant dimension check (run off the asyncio event loop) ---
    def _probe_qdrant() -> tuple[dict | None, str | None]:
        import grpc
        from qdrant_client.http.exceptions import UnexpectedResponse

        from ...retrieval.qdrant_client_factory import create_qdrant_client

        client = create_qdrant_client(url=settings.QDRANT_URL, timeout=5)
        try:
            primary = (
                getattr(settings, "QDRANT_COLLECTION_NAME", None)
                or getattr(settings, "QDRANT_COLLECTION", None)
                or "cora_dense_only"
            )
            candidates = list(dict.fromkeys([primary, "cora_dense_only", "cora"]))
            for name in candidates:
                try:
                    info = client.get_collection(name)
                except UnexpectedResponse as exc:
                    if exc.status_code == 404:
                        continue
                    raise
                except grpc.RpcError as exc:
                    if exc.code() == grpc.StatusCode.NOT_FOUND:
                        continue
                    raise
                vector_config = info.config.params.vectors
                if hasattr(vector_config, "size"):
                    qdrant_dim = vector_config.size
                elif isinstance(vector_config, dict):
                    first = next(iter(vector_config.values()))
                    qdrant_dim = getattr(first, "size", None)
                else:
                    qdrant_dim = None

                found_info = {
                    "collection": name,
                    "vector_dim": qdrant_dim,
                    "points_count": info.points_count,
                }
                dim_warn = None
                if qdrant_dim is not None and qdrant_dim != settings.EMBEDDING_DIM:
                    dim_warn = (
                        f"Embedding dimension mismatch: EMBEDDING_DIM={settings.EMBEDDING_DIM} "
                        f"but Qdrant collection '{name}' has vector size {qdrant_dim}. "
                        f"Re-ingest documents or update EMBEDDING_DIM to {qdrant_dim}."
                    )
                return found_info, dim_warn
            return None, None
        finally:
            client.close()

    qdrant_info = None
    try:
        import asyncio

        qdrant_info, dim_warning = await asyncio.to_thread(_probe_qdrant)
        if dim_warning:
            warnings.append(dim_warning)
    except Exception as e:
        qdrant_info = {"error": type(e).__name__}
        warnings.append("Could not connect to Qdrant.")

    # --- Overall readiness ---
    ready = llm_configured and emb_configured and rerank_configured and search_configured
    # Qdrant dimension mismatch is a warning, not a hard failure (collection may not exist yet)

    # --- Chat readiness ---
    # KB is ready when Qdrant is reachable and has at least one indexed point.
    kb_points = (qdrant_info or {}).get("points_count", 0)
    kb_ready = isinstance(kb_points, int) and kb_points > 0

    # Search is ready when a real provider (not "none") is configured.
    search_ready = search_provider != "none" and search_configured
    # Chat can answer grounded questions only when the LLM is configured and there
    # is at least one answer source (KB or web search).
    chat_ready = llm_configured and (kb_ready or search_ready)

    # --- Cache revisions and config version ---
    # Exposed for debugging: the query cache key folds these in, so a bump
    # here means every cached answer was invalidated.
    try:
        from ...db.revisions import get_revisions
        revisions = get_revisions()
        corpus_revision = revisions.get("corpus_revision", 0)
        config_revision = revisions.get("config_revision", 0)
        config_version = revisions.get("config_version", 0)
        config_version_updated_at = revisions.get("config_version_updated_at")
    except Exception:
        corpus_revision = 0
        config_revision = 0
        config_version = 0
        config_version_updated_at = None

    return ConfigStatusResponse(
        ready=ready,
        llm=llm_status,
        embeddings=emb_status,
        reranker=rerank_status,
        search=search_status,
        qdrant=qdrant_info,
        warnings=warnings,
        chat_ready=chat_ready,
        kb_ready=kb_ready,
        search_ready=search_ready,
        corpus_revision=corpus_revision,
        config_revision=config_revision,
        config_version=config_version,
        config_version_updated_at=config_version_updated_at,
    )
