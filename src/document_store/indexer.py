from __future__ import annotations

from typing import Any, Optional

import asyncio
import re
import threading
import time
import uuid
from functools import lru_cache
from pathlib import Path

from langchain_core.documents import Document
from langchain_qdrant import QdrantVectorStore
from loguru import logger
from qdrant_client import QdrantClient, models

from ..config import get_settings
from ..embeddings import create_embeddings
from ..db.revisions import bump_corpus_revision
from ..db.sqlite_cache import get_sqlite_cache
from .logging_utils import _log_ingestion_stage
from .models import DocumentRecord
from .storage import read_docling_document, read_markdown, read_row_data_file, update_document
from .title_utils import _extract_first_heading
from ..registry_config.registry_patterns import find_document_codes, get_merged_registry_patterns

# Payload field indexes created on the dense collection.
# Must stay in sync with the metadata dict built in chunk_markdown() so the
# query rewriter's filters are usable on the collection.
_PAYLOAD_INDEX_FIELDS = (
    "metadata.doc_store_id",
    "metadata.original_filename",
    "metadata.file_type",
    "metadata.tags",
    "metadata.registry",
    "metadata.category",
    "metadata.publisher",
    "metadata.document_id",
    "metadata.title",
    "metadata.version_number",
    "metadata.registry_document_id",
    "metadata.methodology_codes",
    "metadata.doc_type",
)

# Docling's standard-mode Markdown serializer emits ``<!-- image -->`` for every
# detected image region. These placeholders carry zero retrieval signal, waste
# embedding budget, and produce 14-char garbage chunks. llm_api mode, by
# contrast, sends the page image to an LLM that writes a real text description —
# so we must NOT strip placeholders from llm_api-converted documents.
_IMAGE_PLACEHOLDER_RE = re.compile(r"<!--\s*image\s*-->\s*")

# Debounce the cache *clear* during ingestion bursts. A single ``DELETE`` clears
# the whole backend_cache table, so repeated calls from many documents hitting
# the same burst are coalesced into one call after the delay expires.
# The ``corpus_revision`` is bumped immediately after each Qdrant write, so a
# new query gets a fresh cache key right away and will not hit a stale entry.
# The delayed clear only reclaims the space occupied by now-unreachable rows.
_CACHE_INVALIDATION_DEBOUNCE_SECONDS = 0.7

_invalidation_task: Optional[asyncio.Task] = None
_invalidation_lock = asyncio.Lock()

# Reuse the Qdrant vector store and embeddings client across indexing calls to
# avoid connection churn to Qdrant and the embedding provider (e.g., VoyageAI).
# Initialized lazily on first use and protected by double-checked locking.
_vector_store_singleton: Optional[QdrantVectorStore] = None
_vector_store_lock = threading.Lock()

_ID_FIELD_NAMES = {
    "id",
    "identifier",
    "project id",
    "projectid",
    "project number",
    "record id",
    "recordid",
    "issuance id",
    "issuanceid",
    "reference id",
    "referenceid",
    "document id",
    "documentid",
}


def _doc_type_for_record(record: DocumentRecord) -> Optional[str]:
    """Return the document-type label for a non-dataset record, if any."""
    lookup = {
        p.name: p.doc_type
        for p in get_merged_registry_patterns()
        if p.doc_type
    }
    return lookup.get(record.registry) or lookup.get(record.category)


@lru_cache(maxsize=512)
def _is_id_column(key: str) -> bool:
    return re.sub(r"[^\w]+", " ", key).strip().lower() in _ID_FIELD_NAMES


def _row_canonical_id(record: DocumentRecord, index: int, row: dict[str, str]) -> str:
    """Return a stable ID for a dataset row.

    Prefer a natural id column (Project ID, Record ID, etc.) so the same
    entity stays deduplicated even if row order changes. Fall back to the
    document id plus row index.
    """
    for key, value in row.items():
        if _is_id_column(str(key)) and value and value.strip():
            return f"{record.id}:{value.strip()}"
    return f"{record.id}:{index}"


def _chunk_dataset_rows(
    record: DocumentRecord,
    row_records: list[dict[str, Any]],
    *,
    dataset_truncated: bool = False,
) -> list[Document]:
    """Create one chunk per dataset row with typed row_data metadata."""
    title = record.title or Path(record.original_filename).stem
    shared = {
        "source": record.original_filename,
        "doc_store_id": record.id,
        "original_filename": record.original_filename,
        "file_type": record.extension.lstrip("."),
        "tags": record.tags,
        "document_id": record.document_id,
        "title": title,
        "registry": record.registry,
        "category": record.category,
        "publisher": record.publisher,
        "registry_document_id": record.document_id,
        "version_number": record.version_number,
        "doc_type": "dataset",
        "dataset_truncated": dataset_truncated,
    }
    try:
        has_custom_patterns = bool(get_settings().CUSTOM_REGISTRY_PATTERNS)
    except Exception:
        has_custom_patterns = False

    base_codes = {
        m.upper()
        for m in find_document_codes(f"{record.original_filename or ''}\n{record.document_id or ''}")
    }
    cell_code_cache: dict[str, tuple[str, ...]] = {}

    def _codes_for_token(token: str) -> tuple[str, ...]:
        hit = cell_code_cache.get(token)
        if hit is not None:
            return hit
        found = tuple(m.upper() for m in find_document_codes(token))
        if len(cell_code_cache) < 16_384:
            cell_code_cache[token] = found
        return found

    chunks: list[Document] = []
    for index, raw in enumerate(row_records):
        row = {
            (k if isinstance(k, str) else str(k)): (
                v.strip() if isinstance(v, str) else (str(v).strip() if v is not None else "")
            )
            for k, v in raw.items()
        }
        parts: list[str] = []
        codes = set(base_codes)
        for k, v in row.items():
            if v:
                parts.append(f"{k}: {v}")
                if not has_custom_patterns:
                    codes.update(_codes_for_token(k))
                    codes.update(_codes_for_token(v))
        formatted = "; ".join(parts)
        if has_custom_patterns:
            codes.update(m.upper() for m in find_document_codes(formatted))
        row_id = _row_canonical_id(record, index, row)
        chunk = Document(
            page_content=formatted,
            metadata={
                **shared,
                "row_data": row,
                "row_id": row_id,
                "json_index": index,
                "chunk_index": index,
                "source_chunk_index": index,
                "methodology_codes": sorted(codes) if codes else None,
            },
        )
        chunks.append(chunk)
    return chunks


def _build_chunk_header(record: DocumentRecord) -> str:
    """Return a short source header to prepend to every chunk's page_content.

    The display title is the preferred source string because the converter
    already merges the document_id, publisher, version, and content title into
    it.  If the title is missing, fall back to the original filename; if that
    is also unavailable, return an empty string and skip the prefix.
    """
    return record.title or record.original_filename or ""


def _prepend_header(chunks: list[Document], header: str) -> None:
    """Prepend ``header`` to every chunk's page_content in place.

    A no-op when ``header`` is empty, so callers never need to guard.
    """
    if not header:
        return
    for chunk in chunks:
        chunk.page_content = f"{header}\n\n{chunk.page_content}"


# Docling structure-aware chunking singletons. Created lazily because docling
# only exists where ingestion runs — the query-serving app image does not
# ship it, and module import must stay cheap and dependency-free there.
_docling_md_converter: Optional[Any] = None
_docling_chunker: Optional[Any] = None
_docling_lock = threading.Lock()


def _get_md_converter():
    """Lazy singleton DocumentConverter restricted to the Markdown backend."""
    global _docling_md_converter
    if _docling_md_converter is not None:
        return _docling_md_converter
    with _docling_lock:
        if _docling_md_converter is not None:
            return _docling_md_converter
        from docling.datamodel.base_models import InputFormat
        from docling.document_converter import DocumentConverter

        _docling_md_converter = DocumentConverter(allowed_formats=[InputFormat.MD])
        return _docling_md_converter


def _get_hybrid_chunker():
    """Lazy singleton HybridChunker with a character-counting tokenizer.

    The token unit is arbitrary — the chunking contract is defined in
    characters (``CHUNK_SIZE`` / ``MAX_CONTEXT_CHARS``), so counting
    characters directly is exact, not an approximation.
    """
    global _docling_chunker
    if _docling_chunker is not None:
        return _docling_chunker
    with _docling_lock:
        if _docling_chunker is not None:
            return _docling_chunker
        from docling.chunking import HybridChunker
        from docling_core.transforms.chunker.tokenizer.base import BaseTokenizer

        class _CharTokenizer(BaseTokenizer):
            def count_tokens(self, text: str) -> int:
                return len(text)

            def get_max_tokens(self) -> int:
                return get_settings().CHUNK_SIZE

            def get_tokenizer(self):
                return len

        _docling_chunker = HybridChunker(tokenizer=_CharTokenizer())
        return _docling_chunker


def _docling_document_from_markdown(text: str):
    """Parse stored markdown into a DoclingDocument for structured chunking.

    Docling's Markdown backend recovers pipe tables and inline HTML tables as
    typed TableItems, so every conversion mode — standard, llm_api, uploaded
    .md — funnels through one structure-aware chunk path.
    """
    import io

    from docling_core.types.io import DocumentStream

    result = _get_md_converter().convert(
        DocumentStream(name="document.md", stream=io.BytesIO(text.encode("utf-8")))
    )
    return result.document


def chunk_markdown(
    record: DocumentRecord,
    conversion_result: Optional[Any] = None,
) -> list[Document]:
    header = _build_chunk_header(record)
    if conversion_result is not None and getattr(conversion_result, "row_records", None):
        row_records = conversion_result.row_records
        rows_truncated = bool(getattr(conversion_result, "rows_truncated", False))
    else:
        row_records, rows_truncated = read_row_data_file(record)
    if row_records:
        chunks = _chunk_dataset_rows(record, row_records, dataset_truncated=rows_truncated)
        _prepend_header(chunks, header)
        return chunks

    dl_doc = (
        getattr(conversion_result, "docling_document", None)
        if conversion_result is not None
        else None
    )
    if dl_doc is None and record.conversion_mode == "standard":
        dl_doc = read_docling_document(record)
    from_pdf_ast = dl_doc is not None

    if dl_doc is not None:
        title = record.title or Path(record.original_filename).stem
    else:
        text = read_markdown(record)
        # Strip Docling's ``<!-- image -->`` placeholders from standard-mode
        # conversions. They carry no retrieval signal and produce garbage chunks.
        # llm_api mode writes real image descriptions — keep those.
        if record.conversion_mode == "standard":
            text = _IMAGE_PLACEHOLDER_RE.sub("", text)
        if not text.strip():
            return []

        # Read the title and VCM metadata from the record (single source of truth,
        # extracted once during conversion and persisted). Fall back to the first
        # heading in the markdown if the record has no title (e.g. pre-migration).
        title = record.title or _extract_first_heading(text) or Path(record.original_filename).stem
        dl_doc = _docling_document_from_markdown(text)

    chunker = _get_hybrid_chunker()
    doc_type = _doc_type_for_record(record)

    chunks: list[Document] = []
    for doc_chunk in chunker.chunk(dl_doc):
        meta = doc_chunk.meta.export_json_dict()
        headings = [str(h) for h in (meta.get("headings") or [])]
        # contextualize() prefixes the heading ancestry (title + section path)
        # and captions, so every headed chunk is self-describing.
        page_content = chunker.contextualize(doc_chunk).strip()
        if record.conversion_mode == "standard":
            page_content = _IMAGE_PLACEHOLDER_RE.sub("", page_content).strip()
        if not page_content:
            continue
        # Heading-less chunks (front matter before the first heading, plain
        # uploads) carry no ancestry — restore document identity so retrieval
        # and methodology_codes still see the title.
        if not headings and header:
            page_content = f"{header}\n\n{page_content}"
        elif from_pdf_ast and header and headings[0] != header:
            headings = [header, *headings]
            page_content = f"{header}\n{page_content}"
        page_number = next(
            (
                int(prov.page_no)
                for item in (getattr(doc_chunk.meta, "doc_items", None) or ())
                for prov in (getattr(item, "prov", None) or ())
                if getattr(prov, "page_no", None) is not None
            ),
            None,
        )
        search_text = f"{record.original_filename or ''}\n{record.document_id or ''}\n{page_content}"
        codes = {m.upper() for m in find_document_codes(search_text)}
        chunk_meta: dict[str, Any] = {
            "source": record.original_filename,
            "doc_store_id": record.id,
            "original_filename": record.original_filename,
            "file_type": record.extension.lstrip("."),
            "tags": record.tags,
            # document_id = the VCM registry document ID (e.g.
            # "VM0047"), matching what the query rewriter extracts.
            # The internal doc store ID is in doc_store_id above.
            "document_id": record.document_id,
            "title": title,
            "registry": record.registry,
            "category": record.category,
            "publisher": record.publisher,
            "registry_document_id": record.document_id,
            "version_number": record.version_number,
            "doc_type": doc_type,
            "section": " / ".join(headings) or None,
            "chunk_index": len(chunks),
            "source_chunk_index": len(chunks),
            "methodology_codes": sorted(codes) if codes else None,
        }
        if page_number is not None:
            chunk_meta["page_number"] = page_number
        chunks.append(Document(page_content=page_content, metadata=chunk_meta))
    return chunks


async def index_document(
    record: DocumentRecord,
    job_id: Optional[str] = None,
    conversion_result: Optional[Any] = None,
) -> int:
    update_document(record.id, status="indexing")
    start = time.perf_counter()
    chunks = await asyncio.to_thread(chunk_markdown, record, conversion_result)
    _log_ingestion_stage("indexer", "chunking", record.id, job_id, time.perf_counter() - start, len(chunks))

    await asyncio.to_thread(_replace_document_chunks, record, chunks, job_id)

    # Bump the corpus revision immediately after a successful Qdrant upsert so
    # the query cache key changes right away. The cache clear is still scheduled
    # (debounced) to reclaim the space of stale entries.
    start = time.perf_counter()
    await asyncio.to_thread(bump_corpus_revision)
    _log_ingestion_stage("indexer", "corpus_revision_bump", record.id, job_id, time.perf_counter() - start)

    start = time.perf_counter()
    await schedule_cache_invalidation()
    _log_ingestion_stage("indexer", "cache_invalidation", record.id, job_id, time.perf_counter() - start)

    update_document(record.id, status="indexed", chunk_count=len(chunks), error=None)
    return len(chunks)


async def delete_document_chunks(document_id: str) -> None:
    await asyncio.to_thread(_delete_document_chunks_sync, document_id)

    # Bump the corpus revision immediately after a successful Qdrant delete so
    # the query cache key changes right away, even before the debounced clear.
    await asyncio.to_thread(bump_corpus_revision)

    await schedule_cache_invalidation()


async def invalidate_document_caches() -> None:
    """Clear all cached query results, routing decisions, and rewrites.

    A single ``clear()`` with no handler_type removes every row from
    backend_cache (query, route, rewrite, etc.) — no need to clear
    individual handler types separately.

    The corpus revision is bumped immediately after each Qdrant write
    (``index_document`` / ``delete_document_chunks``) so new queries see a
    changed key right away; this function only reclaims the stale entries.

    Also invalidates the categorical-values cache so newly ingested
    categories/registries are immediately usable as filter values.
    """
    cache = await get_sqlite_cache()
    await cache.clear()

    # Invalidate categorical value cache so new documents' category/registry
    # values are visible to the filter validator without a restart.
    try:
        from ..retrieval.schema_discovery import invalidate_categorical_values_cache

        settings = get_settings()
        invalidate_categorical_values_cache(settings.QDRANT_COLLECTION_NAME)
    except Exception:
        logger.debug("Could not invalidate categorical values cache during ingestion")


async def schedule_cache_invalidation() -> None:
    """Schedule a debounced cache invalidation.

    Multiple calls in rapid succession reset the timer and collapse into a
    single ``invalidate_document_caches()`` call after the debounce delay.
    """
    global _invalidation_task
    async with _invalidation_lock:
        if _invalidation_task is not None:
            _invalidation_task.cancel()
        _invalidation_task = asyncio.create_task(_run_debounced_invalidation())


async def _run_debounced_invalidation() -> None:
    """Wait for the debounce delay, then clear caches."""
    try:
        await asyncio.sleep(_CACHE_INVALIDATION_DEBOUNCE_SECONDS)
        await invalidate_document_caches()
    except asyncio.CancelledError:
        return
    except Exception:
        logger.exception("Debounced cache invalidation failed")
    finally:
        global _invalidation_task
        async with _invalidation_lock:
            current = asyncio.current_task()
            if _invalidation_task is current:
                _invalidation_task = None


def _qdrant_client() -> QdrantClient:
    from ..retrieval.qdrant_client_factory import create_qdrant_client

    settings = get_settings()
    return create_qdrant_client(timeout=settings.QDRANT_TIMEOUT)


def _ensure_collection(client: QdrantClient) -> None:
    settings = get_settings()
    collection_name = settings.QDRANT_COLLECTION_NAME
    if not client.collection_exists(collection_name):
        client.create_collection(
            collection_name=collection_name,
            vectors_config=models.VectorParams(
                size=settings.EMBEDDING_DIM,
                distance=models.Distance.COSINE,
            ),
        )
    # Index every metadata field the indexer writes to payloads so the query
    # rewriter's filters are actually usable. _PAYLOAD_INDEX_FIELDS is the
    # single source of truth shared with chunk_markdown().
    for field in _PAYLOAD_INDEX_FIELDS:
        try:
            client.create_payload_index(
                collection_name=collection_name,
                field_name=field,
                field_schema="keyword",
            )
        except Exception as exc:
            # Index already exists or creation is unsupported — safe to skip.
            logger.debug("Payload index not created for {}: {}", field, exc)


def _get_vector_store() -> QdrantVectorStore:
    """Return the shared QdrantVectorStore instance, creating it lazily.

    The embeddings client and Qdrant client are created once per process and
    reused across all indexing calls. Settings changes after startup do not
    recreate the singleton; restart the process to pick up new provider/url
    configuration.
    """
    global _vector_store_singleton
    if _vector_store_singleton is not None:
        return _vector_store_singleton
    with _vector_store_lock:
        if _vector_store_singleton is not None:
            return _vector_store_singleton
        settings = get_settings()
        client = _qdrant_client()
        _ensure_collection(client)
        embeddings = create_embeddings()
        _vector_store_singleton = QdrantVectorStore(
            client=client,
            collection_name=settings.QDRANT_COLLECTION_NAME,
            embedding=embeddings,
            validate_collection_config=False,
        )
        return _vector_store_singleton


def _replace_document_chunks(
    record: DocumentRecord, chunks: list[Document], job_id: Optional[str] = None
) -> None:
    vector_store = _get_vector_store()
    _delete_document_chunks_sync(record.id, client=vector_store.client)
    if not chunks:
        return

    ids = [str(uuid.uuid5(uuid.NAMESPACE_URL, f"{record.id}:{index}")) for index in range(len(chunks))]
    texts = [chunk.page_content for chunk in chunks]
    metadatas = [chunk.metadata for chunk in chunks]

    start = time.perf_counter()
    settings = get_settings()
    batch_size = settings.EMBEDDING_BATCH_SIZE
    batches = [texts[i : i + batch_size] for i in range(0, len(texts), batch_size)]

    try:
        if len(batches) == 1:
            vectors = vector_store.embeddings.embed_documents(batches[0])
        else:
            # Embed batches sequentially in the same thread. Embedding clients
            # are often not thread-safe (they may reuse a single HTTP client),
            # so avoid ThreadPoolExecutor here. index_document already runs
            # this function inside asyncio.to_thread, so the event loop is not
            # blocked.
            vectors = []
            for batch in batches:
                vectors.extend(vector_store.embeddings.embed_documents(batch))
    except Exception as e:
        logger.exception(
            "Embedding failed for document {}: {}", record.id, e
        )
        raise
    _log_ingestion_stage(
        "indexer", "embedding", record.id, job_id, time.perf_counter() - start, len(chunks)
    )

    points = [
        models.PointStruct(
            id=ids[i],
            vector=vectors[i],
            payload={
                vector_store.content_payload_key: texts[i],
                vector_store.metadata_payload_key: metadatas[i],
            },
        )
        for i in range(len(chunks))
    ]

    start = time.perf_counter()
    upsert_batch_size = settings.QDRANT_UPSERT_BATCH_SIZE
    for i in range(0, len(points), upsert_batch_size):
        try:
            vector_store.client.upsert(
                collection_name=vector_store.collection_name,
                points=points[i : i + upsert_batch_size],
                wait=True,
            )
        except Exception as e:
            logger.exception(
                "Qdrant upsert failed for document {}: {}", record.id, e
            )
            raise
    _log_ingestion_stage("indexer", "upsert", record.id, job_id, time.perf_counter() - start, len(chunks))


def _delete_document_chunks_sync(document_id: str, client: Optional[QdrantClient] = None) -> None:
    qdrant_client = client or _qdrant_client()
    try:
        settings = get_settings()
        if not qdrant_client.collection_exists(settings.QDRANT_COLLECTION_NAME):
            return
        qdrant_client.delete(
            collection_name=settings.QDRANT_COLLECTION_NAME,
            points_selector=models.FilterSelector(
                filter=models.Filter(
                    must=[
                        models.FieldCondition(
                            key="metadata.doc_store_id",
                            match=models.MatchValue(value=document_id),
                        )
                    ]
                )
            ),
            wait=True,
        )
    finally:
        if client is None:
            qdrant_client.close()
