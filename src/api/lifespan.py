"""
Application Lifespan Manager

Handles FastAPI application startup and shutdown lifecycle including:
- Component initialization (retriever, LLM client, orchestrator)
- Graceful shutdown with cleanup
"""
import asyncio
from contextlib import asynccontextmanager
from threading import Lock
from loguru import logger

from ..config import get_settings, reload_settings, get_collection_threshold
from .async_query_jobs import get_async_query_job_manager
from ..db.database import run_migrations
from ..query_processing.llm_factory import create_llm_client, is_llm_configured

# Global component instances
retriever = None
llm_client = None  # LLMClient (GeminiClient or OpenAICompatibleClient)
rag_orchestrator = None
citation_manager = None

# Docling DocumentConverter singleton (lazy — built on first standard PDF conversion,
# not at startup, so a missing Docling install never breaks app startup). None until
# first successful build; stays None if Docling is not installed.
_docling_converter = None
_docling_lock = Lock()

_llm_swap_lock = asyncio.Lock()

# Initialization state tracking
initialization_complete = False
setup_required = False  # True when the app booted without a configured LLM
initialization_errors = []

# Graceful shutdown state
shutdown_event = asyncio.Event()


async def _attach_sqlite_cache(client) -> None:
    """Attach the shared SQLite query cache to an LLM client (non-critical).

    ``FallbackLLMClient.attach_sqlite_cache`` propagates to its inner clients,
    so callers only ever attach to the top-level client.
    """
    try:
        from ..db.sqlite_cache import get_sqlite_cache
        cache = await get_sqlite_cache()
        if cache is not None:
            client.attach_sqlite_cache(cache)
    except Exception as e:
        logger.warning(f"Failed to wire SQLite cache into LLM client (non-critical): {e}")


async def _build_orchestrator(client):
    """Build a StreamingRAGOrchestrator for ``client`` using the existing retriever.

    Raises on failure — callers keep their own error handling (startup records
    an init error; hot-swap returns a failure dict).
    """
    settings = get_settings()
    from ..agents import OrchestratorConfig
    from ..agents.streaming_orchestrator import StreamingRAGOrchestrator

    orchestrator_config = OrchestratorConfig(
        enable_rewriting=settings.ENABLE_QUERY_REWRITING,
        use_quick_rewrite=settings.USE_QUICK_REWRITE,
        enable_routing=settings.ENABLE_ROUTING,
        retrieval_k=settings.ROUND1_K,
        retrieval_threshold=settings.ROUND1_THRESHOLD,
        retrieval_rounds=settings.DARTBOARD_ROUNDS,
        kb_min_top_relevance_score=get_collection_threshold(
            settings, "KB_MIN_TOP_RELEVANCE_SCORE"
        ),
        # SEARCH_PROVIDER=none means no provider exists: web routing is off
        # entirely, not just "search returns nothing".
        enable_web_search=(
            settings.ENABLE_WEB_SEARCH
            and settings.SEARCH_PROVIDER.strip().lower() != "none"
        ),
        enable_web_supplement_relevance_check=settings.ENABLE_WEB_SUPPLEMENT_RELEVANCE_CHECK,
        web_supplement_relevance_confidence_threshold=getattr(
            settings,
            "WEB_SUPPLEMENT_RELEVANCE_CONFIDENCE_THRESHOLD",
            0.8,
        ),
        enable_validation=settings.ENABLE_VALIDATION,
        max_total_time_ms=settings.RAG_TIMEOUT_MS,
    )

    return await StreamingRAGOrchestrator.create(
        llm_client=client,
        retriever=retriever,
        answer_generator=client,
        config=orchestrator_config,
    )


async def initialize_components():
    """Initialize heavy components in background."""
    global retriever, llm_client, rag_orchestrator, citation_manager, initialization_complete, setup_required

    # Clear previous initialization errors for fresh state
    initialization_errors.clear()

    # Import here to avoid triggering module-level get_settings() during app startup
    from ..retrieval.langchain_retriever import LangChainRetriever
    from ..citations import CitationManager
    
    settings = get_settings()

    # One-time cleanup for upgraded installs: the conversation-memory feature
    # was removed; drop its orphaned Qdrant collection. Fail-soft — an inert
    # leftover collection must never break startup. Skipped if the operator
    # configured the document collection itself to use that name.
    try:
        from ..document_store.indexer import _qdrant_client
        qc = _qdrant_client()
        if (
            settings.QDRANT_COLLECTION_NAME != "cora_memories"
            and qc.collection_exists("cora_memories")
        ):
            qc.delete_collection("cora_memories")
            logger.info("Dropped retired cora_memories collection")
    except Exception:
        pass

    try:
        logger.info("Initializing retriever...")
        retriever = LangChainRetriever(retrieval_rounds=settings.DARTBOARD_ROUNDS)
        logger.info("Retriever initialized successfully")
    except Exception as e:
        error_msg = f"Failed to initialize retriever: {type(e).__name__}: {str(e)}"
        logger.error(error_msg, exc_info=True)
        initialization_errors.append({"component": "retriever", "error": error_msg})
    
    new_client = None
    new_orchestrator = None
    try:
        setup_required = not is_llm_configured()
        if setup_required:
            logger.warning(
                "No LLM provider configured. The app will start in setup mode. "
                "Configure via /v1/settings/llm endpoint or .env file."
            )
        else:
            logger.info("Initializing LLM client...")
            new_client = create_llm_client()
            logger.info(f"LLM client initialized: {type(new_client).__name__}")
    except Exception as e:
        error_msg = f"Failed to initialize LLM client: {type(e).__name__}: {str(e)}"
        logger.error(error_msg, exc_info=True)
        initialization_errors.append({"component": "llm_client", "error": error_msg})

    if new_client is not None:
        await _attach_sqlite_cache(new_client)

    if retriever and new_client:
        try:
            logger.info("Initializing RAG Orchestrator...")
            new_orchestrator = await _build_orchestrator(new_client)
            logger.info("RAG Orchestrator initialized successfully")
        except Exception as e:
            error_msg = f"Failed to initialize RAG Orchestrator: {type(e).__name__}: {str(e)}"
            logger.error(error_msg, exc_info=True)
            initialization_errors.append({"component": "rag_orchestrator", "error": error_msg})
    
    
    try:
        logger.info("Initializing Citation Manager...")
        citation_manager = CitationManager()
        logger.info("Citation Manager initialized successfully")
    except Exception as e:
        error_msg = f"Failed to initialize Citation Manager: {type(e).__name__}: {str(e)}"
        logger.error(error_msg, exc_info=True)
        initialization_errors.append({"component": "citation_manager", "error": error_msg})
    
    # Publish the new LLM client + orchestrator atomically, using the same
    # lock that protects runtime hot-swaps.
    if new_client is not None and new_orchestrator is not None:
        async with _llm_swap_lock:
            llm_client = new_client
            rag_orchestrator = new_orchestrator

    # Check critical components
    if retriever is None or llm_client is None or rag_orchestrator is None:
        if setup_required:
            logger.warning("LLM not configured — running in setup mode. Visit /setup to configure.")
        else:
            logger.critical("Critical components failed to initialize. Service cannot operate.")
            logger.critical(f"Initialization errors: {initialization_errors}")
        initialization_complete = False
    else:
        await _finalize_initialization()


async def _finalize_initialization() -> None:
    """Complete initialization once all critical components exist.

    Runs the steps that require a live retriever + LLM client + orchestrator:
    start async query queue workers and pre-populate the filter-field schema
    cache. Called from ``initialize_components()`` at startup and from
    ``hot_swap_llm_client()`` when the app booted in setup mode (no LLM
    configured at startup).
    """
    global initialization_complete

    try:
        settings = get_settings()

        # Start async query queue workers
        async_job_manager = get_async_query_job_manager()
        await async_job_manager.configure(
            max_queue_size=settings.ASYNC_QUERY_QUEUE_MAX_SIZE,
            job_ttl_seconds=settings.ASYNC_QUERY_JOB_TTL_SECONDS,
            per_caller_queue_max=settings.ASYNC_QUERY_PER_CALLER_QUEUE_MAX_SIZE,
        )
        await async_job_manager.start(worker_count=settings.ASYNC_QUERY_WORKERS)

        # Pre-populate the dynamic filter-field cache. This makes
        # synchronous Qdrant scroll calls; doing it here (in a thread)
        # keeps the first user query from blocking the event loop.
        try:
            collection_name = getattr(settings, "QDRANT_COLLECTION_NAME", None)
            if collection_name:
                from ..retrieval.schema_discovery import discover_fields_from_payloads
                await asyncio.to_thread(discover_fields_from_payloads, collection_name)
                logger.info("Filter-field schema discovery completed")
        except Exception as e:
            logger.warning(f"Filter-field discovery failed (non-critical): {e}")

        initialization_complete = True
        logger.info("All components initialized successfully")
    except Exception as e:
        error_msg = f"Failed to initialize async query manager: {type(e).__name__}: {str(e)}"
        logger.error(error_msg, exc_info=True)
        initialization_errors.append({"component": "async_query_jobs", "error": error_msg})
        initialization_complete = False




@asynccontextmanager
async def lifespan(app):
    """Application lifespan manager for startup and shutdown."""
    
    logger.info("Starting VCM Assistant API...")
    
    # Run SQLite migrations synchronously before starting components.
    # A failed migration must abort startup: serving on a half-applied schema
    # produces far worse failures than refusing to boot.
    run_migrations()
    reload_settings(bump_version=False)
    logger.info("SQLite migrations completed successfully")

    # Ensure document store tables exist once at startup (avoids per-request checks)
    try:
        from ..document_store.storage import ensure_document_store_tables, recover_interrupted_documents
        ensure_document_store_tables()
        logger.info("Document store tables ensured")
        # Recover documents left in-flight by a previous crash. In worker
        # mode the API skips this: it starts concurrently with the worker,
        # and marking in-flight work 'failed' would only be overwritten to
        # 'indexed' by the still-running worker. The worker owns recovery.
        dispatch_mode = getattr(get_settings(), "INGESTION_DISPATCH", "in_process")
        if dispatch_mode != "worker":
            try:
                recovered = recover_interrupted_documents()
                if recovered:
                    logger.warning(
                        f"Recovered {recovered} document(s) stuck in an in-flight status "
                        "after server restart — marked as failed."
                    )
            except Exception as e:
                logger.error(f"Document store recovery sweep failed: {e}")

        # In worker-dispatch mode, warn if no ingest-worker is running so the
        # operator knows uploads will sit in 'queued' indefinitely.
        if dispatch_mode == "worker":
            try:
                from ..document_store.worker import is_worker_alive
                if not is_worker_alive():
                    logger.warning(
                        "INGESTION_DISPATCH=worker but no ingest-worker heartbeat "
                        "detected. Document uploads will be queued but NOT processed "
                        "until the ingest-worker container is started."
                    )
            except Exception as e:
                logger.debug(f"Could not check worker heartbeat: {e}")
    except Exception as e:
        logger.error(f"Failed to ensure document store tables: {e}")
    
    # Start initialization in background task
    init_task = asyncio.create_task(initialize_components())
    
    try:
        # Yield immediately to allow FastAPI to start listening on port
        yield
    finally:
        # Shutdown: Clean up resources
        logger.info("Shutting down VCM Assistant API...")
        shutdown_event.set()

        # Stop async query queue workers
        try:
            async_job_manager = get_async_query_job_manager()
            await async_job_manager.stop()
        except Exception as e:
            logger.error(
                f"Failed to stop async query manager during shutdown: {type(e).__name__}: {str(e)}",
                exc_info=True,
            )
        
        # Cancel init task if still running
        if not init_task.done():
            init_task.cancel()
            try:
                await init_task
            except asyncio.CancelledError:
                pass
        
        # Allow in-flight requests to complete (grace period)
        await asyncio.sleep(2)
        logger.info("Shutdown complete")


def get_retriever():
    """Get the retriever instance. Returns None if not initialized."""
    return retriever


def get_gemini_client():
    """Get the LLM client instance. Returns None if not initialized.

    Kept as get_gemini_client() for backwards compatibility with existing callers.
    Returns the LLMClient (GeminiClient or OpenAICompatibleClient).
    """
    return llm_client


def get_llm_client():
    """Get the LLM client instance. Returns None if not initialized."""
    return llm_client


async def hot_swap_llm_client() -> dict:
    """Rebuild the LLM client and RAG orchestrator from current settings.

    Called after the user switches providers via the settings API. Reuses the
    existing retriever and citation_manager - only the LLM client and
    orchestrator are rebuilt. This avoids a full server restart.

    The swap is atomic under a lock: if orchestrator rebuild fails, neither
    global is updated, so callers never see a mismatched client/orchestrator.

    Returns:
        Dict with success status and client type name, or error details.
    """
    global llm_client, rag_orchestrator, setup_required

    if not is_llm_configured():
        return {"success": False, "error": "No LLM provider configured"}

    async with _llm_swap_lock:
        try:
            new_client = create_llm_client()
            logger.info(
                f"Hot-swap: new LLM client created: {type(new_client).__name__} "
                f"(model: {getattr(new_client, 'model_main', 'unknown')})"
            )
        except Exception as e:
            error_msg = f"Hot-swap failed during client creation: {type(e).__name__}: {e}"
            logger.error(error_msg, exc_info=True)
            return {"success": False, "error": error_msg}

        # Wire SQLite cache into the new client (same as startup path).
        await _attach_sqlite_cache(new_client)

        new_orchestrator = None
        # Rebuild the orchestrator with the new client, reusing the existing
        # retriever and citation_manager.
        if retriever is not None:
            try:
                new_orchestrator = await _build_orchestrator(new_client)
                logger.info("Hot-swap: RAG orchestrator rebuilt successfully")
            except Exception as e:
                error_msg = f"Hot-swap: orchestrator rebuild failed: {type(e).__name__}: {e}"
                logger.error(error_msg, exc_info=True)
                return {"success": False, "error": error_msg}
        else:
            logger.warning("Hot-swap: retriever not available, skipping orchestrator rebuild")

        # Atomic update: client and orchestrator move together. When the
        # retriever is unavailable the orchestrator becomes None — a
        # consistent pair, not an old orchestrator bound to the old client.
        llm_client = new_client
        rag_orchestrator = new_orchestrator
        setup_required = False

    # Setup-mode path: the app booted without an LLM, so the deferred
    # initialization steps (job manager, schema discovery) never ran.
    # Complete them now that all components exist.
    if (
        not initialization_complete
        and retriever is not None
        and llm_client is not None
        and rag_orchestrator is not None
    ):
        logger.info("Hot-swap: completing deferred initialization")
        await _finalize_initialization()

    return {
        "success": True,
        "client_type": type(new_client).__name__,
        "model": getattr(new_client, "model_main", "unknown"),
    }



def get_rag_orchestrator():
    """Get the RAG orchestrator instance. Returns None if not initialized."""
    return rag_orchestrator


def get_citation_manager():
    """Get the citation manager instance. Returns None if not initialized."""
    return citation_manager


def get_initialization_status():
    """Get initialization status for health checks.

    Raw exception details stay in server logs; the public payload only names
    the failed component so health endpoints don't leak internals (paths,
    connection strings, library versions).
    """
    return {
        "complete": initialization_complete,
        "setup_required": setup_required,
        "errors": [
            {"component": error["component"], "error": "Initialization failed"}
            for error in initialization_errors
        ],
        "components": {
            "retriever": retriever is not None,
            "llm_client": llm_client is not None,
            "rag_orchestrator": rag_orchestrator is not None,
            "citation_manager": citation_manager is not None,
        }
    }


def _resolve_docling_threads(configured: int) -> int:
    """Resolve the CPU thread count for Docling's native inference/parser pools."""
    if configured > 0:
        return configured
    import math
    import os
    from pathlib import Path

    # Respect Linux container CPU quotas (cgroup v2 / v1) so a 2-vCPU container
    # on a 16-core host does not oversubscribe ONNX Runtime / OpenMP threads.
    try:
        cpu_max = Path("/sys/fs/cgroup/cpu.max")
        if cpu_max.exists():
            parts = cpu_max.read_text(encoding="utf-8").strip().split()
            if len(parts) == 2 and parts[0] != "max":
                quota, period = int(parts[0]), int(parts[1])
                if quota > 0 and period > 0:
                    return max(1, min(4, math.ceil(quota / period)))
        cfs_quota = Path("/sys/fs/cgroup/cpu/cpu.cfs_quota_us")
        cfs_period = Path("/sys/fs/cgroup/cpu/cpu.cfs_period_us")
        if cfs_quota.exists() and cfs_period.exists():
            quota = int(cfs_quota.read_text(encoding="utf-8").strip())
            period = int(cfs_period.read_text(encoding="utf-8").strip())
            if quota > 0 and period > 0:
                return max(1, min(4, math.ceil(quota / period)))
    except Exception:
        pass
    return max(1, min(4, os.cpu_count() or 2))


def _build_docling_converter():
    """Construct a Docling DocumentConverter from settings (classical, non-VLM).

    Lazy-imports Docling so app startup never fails when Docling is not installed
    (INSTALL_INGESTION=false). Only the classical pipeline is configured: layout
    model + OCR + table structure. Formula/code/picture enrichment are left off
    (they load VLMs: CodeFormulaV2 / SmolVLM) — do_formula_enrichment is the single
    opt-in knob via DOCUMENT_DOCLING_DO_FORMULAS. Models load once and are reused.
    """
    from pathlib import Path

    from docling.datamodel.backend_options import ThreadedDoclingParseBackendOptions
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import (
        AcceleratorOptions,
        PdfPipelineOptions,
        TableFormerMode,
    )
    from docling.document_converter import DocumentConverter, PdfFormatOption

    settings = get_settings()
    num_threads = _resolve_docling_threads(settings.DOCUMENT_DOCLING_NUM_THREADS)

    pipeline_options = PdfPipelineOptions(
        accelerator_options=AcceleratorOptions(num_threads=num_threads),
        do_ocr=settings.DOCUMENT_DOCLING_DO_OCR,
        do_table_structure=settings.DOCUMENT_DOCLING_DO_TABLES,
        do_formula_enrichment=settings.DOCUMENT_DOCLING_DO_FORMULAS,
        enable_remote_services=False,
        document_timeout=settings.DOCUMENT_DOCLING_TIMEOUT,
    )

    # OCR engine is swappable via setting. RapidOCR is our default (lightweight,
    # ONNX-based, no C deps). Docling's built-in default is EasyOCR, so every
    # engine must be set explicitly — including RapidOCR.
    engine = settings.DOCUMENT_DOCLING_OCR_ENGINE.lower()
    if engine == "rapidocr":
        from docling.datamodel.pipeline_options import RapidOcrOptions

        # VCM documents are English. Docling's default is Chinese, which would
        # download Chinese PP-OCRv4 models and produce worse OCR on English text.
        pipeline_options.ocr_options = RapidOcrOptions(lang=["en"])
    elif engine == "tesseract":
        from docling.datamodel.pipeline_options import TesseractOcrOptions

        pipeline_options.ocr_options = TesseractOcrOptions()
    elif engine == "easyocr":
        from docling.datamodel.pipeline_options import EasyOcrOptions

        pipeline_options.ocr_options = EasyOcrOptions(lang=["en"])
    elif engine == "onnxtr":
        from docling_ocr_onnxtr import OnnxtrOcrOptions

        pipeline_options.ocr_options = OnnxtrOcrOptions()
        pipeline_options.allow_external_plugins = True
    else:
        logger.warning(
            "Unknown DOCUMENT_DOCLING_OCR_ENGINE '%s'; falling back to RapidOCR.", engine
        )
        from docling.datamodel.pipeline_options import RapidOcrOptions

        pipeline_options.ocr_options = RapidOcrOptions(lang=["en"])

    # TableFormer accuracy vs speed.
    if settings.DOCUMENT_DOCLING_TABLE_MODE.lower() == "fast":
        pipeline_options.table_structure_options.mode = TableFormerMode.FAST
    else:
        pipeline_options.table_structure_options.mode = TableFormerMode.ACCURATE

    # Layout inference engine. OnnxRuntime runs the same Heron weights ~30%
    # faster on CPU with byte-identical markdown (benchmarked on VCM docs).
    layout_engine = settings.DOCUMENT_DOCLING_LAYOUT_ENGINE.lower()
    if layout_engine in ("onnxruntime", "transformers"):
        from docling.datamodel.object_detection_engine_options import (
            OnnxRuntimeObjectDetectionEngineOptions,
            TransformersObjectDetectionEngineOptions,
        )
        from docling.datamodel.pipeline_options import LayoutObjectDetectionOptions

        layout_options = LayoutObjectDetectionOptions()
        layout_options.engine_options = (
            OnnxRuntimeObjectDetectionEngineOptions()
            if layout_engine == "onnxruntime"
            else TransformersObjectDetectionEngineOptions()
        )
        pipeline_options.layout_options = layout_options
    else:
        logger.warning(
            "Unknown DOCUMENT_DOCLING_LAYOUT_ENGINE '%s'; using Docling default.",
            layout_engine,
        )

    # Pre-baked model artifacts (offline / Docker volume). When set, Docling loads
    # models from here instead of fetching on first use.
    if settings.DOCLING_ARTIFACTS_PATH:
        pipeline_options.artifacts_path = Path(settings.DOCLING_ARTIFACTS_PATH)

    return DocumentConverter(
        format_options={
            InputFormat.PDF: PdfFormatOption(
                pipeline_options=pipeline_options,
                backend_options=ThreadedDoclingParseBackendOptions(
                    parser_threads=min(4, num_threads)
                ),
            ),
        }
    )


def get_docling_converter():
    """Get the Docling DocumentConverter singleton (lazy init, double-checked lock).

    Returns None if Docling is not installed or failed to initialize. The converter
    is built on first use — not at startup — so missing Docling never breaks app
    startup, and model weights download lazily on the first conversion.
    """
    global _docling_converter
    if _docling_converter is not None:
        return _docling_converter
    with _docling_lock:
        if _docling_converter is not None:
            return _docling_converter
        try:
            _docling_converter = _build_docling_converter()
            logger.info("Docling converter initialized (classical, non-VLM pipeline)")
        except ImportError:
            logger.warning("Docling is not installed; standard PDF mode unavailable.")
            return None
        except Exception as e:
            logger.exception("Failed to initialize Docling converter: {}", e)
            return None
    return _docling_converter
