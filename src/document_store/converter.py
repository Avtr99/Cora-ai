from __future__ import annotations

import asyncio
import base64
import csv
import io
import json
import re
from pathlib import Path
from typing import Any, Optional

from loguru import logger

from ..config import get_settings
from ..document_loader.metadata_extractor import get_metadata_extractor
from ..query_processing.llm_factory import get_llm_settings
from .files import _atomic_write_text, docling_doc_path, write_docling_document
from .models import DocumentRecord
from .storage import update_document
from .title_utils import _build_display_title, _clean_display_name, _extract_content_title

_TEXT_EXTENSIONS = {".md", ".txt"}
_STRUCTURED_TEXT_EXTENSIONS = {".csv", ".json", ".jsonl"}
_PDF_EXTENSIONS = {".pdf"}


class ConversionResult:
    def __init__(
        self,
        markdown: str,
        page_count: Optional[int] = None,
        warnings: Optional[list[str]] = None,
        metadata: Optional[dict[str, Any]] = None,
        row_records: Optional[list[dict[str, Any]]] = None,
        rows_truncated: bool = False,
        docling_document: Optional[Any] = None,
    ) -> None:
        self.markdown = markdown
        self.page_count = page_count
        self.warnings = warnings or []
        self.metadata = metadata or {}
        self.row_records = row_records
        self.rows_truncated = rows_truncated
        self.docling_document = docling_document


def _ensure_title(
    markdown: str,
    filename: str,
    metadata: dict[str, Any],
    extension: str = "",
) -> str:
    """Prepend the best human-readable title derived from content and filename.

    ``metadata`` is the VCM metadata extracted once by MetadataExtractor; the
    title is stored in it so callers can persist it without re-extracting.

    For uploaded Markdown files, an existing H1 is preserved as the document's
    top-level heading (the user wrote it intentionally). For other formats,
    the converter usually injects a filename-based placeholder H1, so it is
    replaced with the extracted title.
    """
    content_title = _extract_content_title(markdown, metadata.get("document_id"))
    title = _build_display_title(metadata, content_title, filename)
    if not title:
        return markdown
    # Store the final title back into metadata so the caller can persist it.
    metadata["title"] = title
    first_line = markdown.split("\n", 1)[0].strip()
    has_h1 = re.match(r"^#\s+", first_line) is not None
    is_markdown_file = extension.lower() == ".md"

    # Preserve user-authored H1s in Markdown files; replace placeholder H1s
    # produced by the converter for other formats.
    if is_markdown_file and has_h1:
        return markdown
    if has_h1:
        markdown = re.sub(r"^#\s+.*$", f"# {title}", markdown, count=1, flags=re.MULTILINE)
    else:
        markdown = f"# {title}\n\n{markdown}"
    return markdown


async def convert_document(record: DocumentRecord) -> ConversionResult:
    update_document(record.id, status="converting")
    extension = record.extension.lower()
    source_path = Path(record.original_path)
    display_name = _clean_display_name(record.original_filename)
    if extension in _TEXT_EXTENSIONS:
        result = await asyncio.to_thread(_convert_text_file, source_path, extension, display_name)
    elif extension in _STRUCTURED_TEXT_EXTENSIONS:
        result = await asyncio.to_thread(_convert_structured_text_file, source_path, extension, display_name)
    elif extension in _PDF_EXTENSIONS:
        if record.conversion_mode == "llm_api":
            result = await _convert_pdf_with_llm_api(source_path)
        elif record.conversion_mode == "local_vlm":
            raise ValueError(
                "local_vlm mode has been removed. Use 'standard' (Docling, free, CPU) "
                "or 'llm_api' (AI service, higher accuracy). For a local VLM, point "
                "llm_api at a local vLLM server via OPENAI_BASE_URL."
            )
        else:
            result = await asyncio.to_thread(_convert_pdf_with_docling_standard, source_path)
    else:
        raise ValueError(f"Unsupported file type: {extension}")

    # Extract VCM metadata once from the converted content + filename.
    # This is the single source of truth for registry, publisher, document_id,
    # version, and title — persisted to DocumentRecord and read by the indexer.
    metadata = get_metadata_extractor().extract(result.markdown, record.original_filename)
    result.markdown = _ensure_title(
        result.markdown, record.original_filename, metadata, extension=record.extension
    )
    if result.docling_document is not None and metadata.get("title"):
        _sync_docling_title(result.docling_document, metadata["title"])
    result.metadata = metadata
    return result


def write_converted_markdown(record: DocumentRecord, result: ConversionResult) -> Path:
    if not record.converted_path:
        raise ValueError("Converted path is not configured")
    converted_path = Path(record.converted_path)
    _atomic_write_text(converted_path, result.markdown.strip() + "\n")
    if result.docling_document is not None:
        write_docling_document(record, result.docling_document)
    else:
        docling_doc_path(record).unlink(missing_ok=True)
    update_document(
        record.id,
        converted_path=str(converted_path),
        page_count=result.page_count,
        warnings=result.warnings,
    )
    return converted_path


def _convert_text_file(path: Path, extension: str, display_name: str) -> ConversionResult:
    text = _read_text(path)
    if extension == ".md":
        return ConversionResult(text)
    return ConversionResult(f"# {display_name}\n\n```text\n{text}\n```")


def _convert_structured_text_file(path: Path, extension: str, display_name: str) -> ConversionResult:
    if extension == ".csv":
        return _convert_csv(path, display_name)
    if extension == ".jsonl":
        return _convert_jsonl(path, display_name)
    return _convert_json(path, display_name)


# Hard cap on CSV rows converted to markdown / row_records. Rows beyond this
# are dropped; the truncation flag is persisted in the row sidecar so the
# structured retrieval path reports counts as lower bounds instead of totals.
_CSV_MAX_ROWS = 50_000
_CSV_MARKDOWN_PREVIEW_ROWS = 200
# 10 MB per cell (safe on both 32-bit Windows C long and 64-bit Linux) so wide
# registry text/GeoJSON cells do not trip stdlib csv's 128 KB default limit.
_CSV_MAX_FIELD_SIZE = 10 * 1024 * 1024
if csv.field_size_limit() < _CSV_MAX_FIELD_SIZE:
    csv.field_size_limit(_CSV_MAX_FIELD_SIZE)


def _convert_csv(path: Path, display_name: str) -> ConversionResult:
    # Read every cell as raw text via stdlib csv: identifiers with leading zeros
    # (project/serial IDs) survive untouched without DataFrame.iterrows() boxing.
    raw_text = _read_text(path).lstrip("\ufeff")
    if not raw_text.strip():
        return ConversionResult(f"# {path.name}\n\nThis CSV file is empty.")

    reader = csv.reader(io.StringIO(raw_text, newline=""))
    header_row = next((row for row in reader if any(cell.strip() for cell in row)), None)
    if not header_row:
        return ConversionResult(f"# {path.name}\n\nThis CSV file is empty.")

    def _unique_name(base: str, taken: set[str] | dict[str, Any]) -> str:
        candidate = base
        suffix = 1
        while candidate in taken:
            candidate = f"{base}.{suffix}"
            suffix += 1
        return candidate

    columns: list[str] = []
    used_names: set[str] = set()
    for col_idx, raw_col in enumerate(header_row):
        name = _unique_name(raw_col.strip() or f"Unnamed: {col_idx}", used_names)
        used_names.add(name)
        columns.append(name)
    num_cols = len(columns)
    row_records: list[dict[str, Any]] = []
    preview_lines: list[str] = []
    raw_rows_read = 0

    for raw_values in reader:
        if not raw_values:
            continue
        if raw_rows_read >= _CSV_MAX_ROWS:
            break
        raw_rows_read += 1
        row_record: dict[str, str] = {}
        parts: list[str] = []
        for col_idx, column in enumerate(columns):
            val = raw_values[col_idx].strip() if col_idx < len(raw_values) else ""
            row_record[column] = val
            if val:
                parts.append(f"{column}: {val}")
        if len(raw_values) > num_cols:
            for extra_idx in range(num_cols, len(raw_values)):
                extra_col = _unique_name(f"Unnamed: {extra_idx}", row_record)
                val = raw_values[extra_idx].strip()
                row_record[extra_col] = val
                if val:
                    parts.append(f"{extra_col}: {val}")
        if parts:
            row_records.append(row_record)
            if len(row_records) <= _CSV_MARKDOWN_PREVIEW_ROWS:
                preview_lines.append(f"### Row {raw_rows_read}")
                preview_lines.append("; ".join(parts))
                preview_lines.append("")

    if raw_rows_read == 0:
        return ConversionResult(f"# {path.name}\n\nThis CSV file is empty.")

    truncated = raw_rows_read >= _CSV_MAX_ROWS
    lines = [f"# {display_name}", "", f"Rows included: {raw_rows_read}", "", "## Columns", ""]
    lines.extend(f"- {column}" for column in columns)
    lines.extend(["", "## Records", ""])
    lines.extend(preview_lines)
    if len(row_records) > _CSV_MARKDOWN_PREVIEW_ROWS:
        lines.append(
            f"_Preview capped at {_CSV_MARKDOWN_PREVIEW_ROWS} of {len(row_records)} rows; "
            f"all {len(row_records)} rows are indexed._"
        )
    warnings = []
    if truncated:
        warnings.append("Only the first 50,000 rows were converted. Split very large files for best results.")
    return ConversionResult(
        "\n".join(lines), warnings=warnings, row_records=row_records,
        rows_truncated=truncated,
    )


def _convert_json(path: Path, display_name: str) -> ConversionResult:
    data = json.loads(_read_text(path))
    row_records = [
        item for item in data
        if isinstance(item, dict) and any(
            value is not None and str(value).strip() for value in item.values()
        )
    ] if isinstance(data, list) else []
    return ConversionResult(
        f"# {display_name}\n\n```json\n{json.dumps(data, indent=2, ensure_ascii=False)}\n```",
        row_records=row_records,
    )


def _convert_jsonl(path: Path, display_name: str) -> ConversionResult:
    lines = [f"# {display_name}", "", "## Records", ""]
    row_records: list[dict[str, Any]] = []
    for idx, raw_line in enumerate(_read_text(path).splitlines(), start=1):
        if not raw_line.strip():
            continue
        data = json.loads(raw_line)
        if isinstance(data, dict) and any(
            value is not None and str(value).strip() for value in data.values()
        ):
            row_records.append(data)
        lines.append(f"### Record {idx}")
        lines.append("```json")
        lines.append(json.dumps(data, indent=2, ensure_ascii=False))
        lines.append("```")
        lines.append("")
    return ConversionResult("\n".join(lines), row_records=row_records)


# Emitted by docling-core's Markdown serializer for detected formula regions
# when no VLM enrichment ran (see FormulaItem handling in serializer/markdown.py).
_DOCLING_FORMULA_PLACEHOLDER = "<!-- formula-not-decoded -->"
_REDACTED_FORMULA_PLACEHOLDER = (
    "[Formula: omitted in Standard mode. See original PDF or use LLM API mode.]"
)

# A page whose native (non-OCR) text layer has fewer characters than this is
# treated as image-only/scanned for the coverage heuristic below.
_NATIVE_TEXT_MIN_CHARS_PER_PAGE = 100
# Warn when more than half the pages lack a native text layer.
_SCANNED_PAGE_FRACTION_THRESHOLD = 0.5


def _native_text_coverage(path: Path) -> float:
    """Fraction of pages with a usable native (non-OCR) text layer.

    Uses PyMuPDF (already installed for llm_api page rendering) to read the
    PDF's embedded text layer directly — independent of whatever Docling/OCR
    produced. Born-digital PDFs score ~1.0; scanned PDFs score ~0.0.
    """
    import fitz

    with fitz.open(str(path)) as pdf:
        total = pdf.page_count
        if total == 0:
            return 1.0
        # Exact early exit: once enough pages have native text to clear the
        # scanned-page threshold, coverage >= threshold is guaranteed. If fewer
        # pages clear it, scan every page so scanned_pct in the warning is exact.
        needed = total * _SCANNED_PAGE_FRACTION_THRESHOLD
        pages_with_text = 0
        for page in pdf:
            if len(page.get_text("text", flags=0).strip()) >= _NATIVE_TEXT_MIN_CHARS_PER_PAGE:
                pages_with_text += 1
                if pages_with_text >= needed:
                    return max(pages_with_text / total, _SCANNED_PAGE_FRACTION_THRESHOLD)
        return pages_with_text / total


def _recover_docling_formulas_in_place(doc: Any) -> bool:
    """Replace undecoded FormulaItems on ``doc`` with a redacted TextItem in-place.

    Without VLM formula enrichment, Docling's raw PDF text layer flattens
    fractions, subscripts, and summations into broken math (e.g. ``1/3`` ->
    ``13``). Replacing undecoded ``FormulaItem`` entries with a clean
    ``TextItem`` placeholder avoids indexing false equations, keeps Pydantic
    union types valid for ``save_as_json``/``load_from_json``, avoids ``$$...$$``
    wrapping, and preserves ``page_no`` provenance for ``HybridChunker``.
    """
    texts = getattr(doc, "texts", None)
    if not isinstance(texts, list):
        return False
    try:
        from docling_core.types.doc import DocItemLabel, TextItem
    except ImportError:
        return False
    for idx, item in enumerate(texts):
        if getattr(item, "label", None) == DocItemLabel.FORMULA and not getattr(item, "text", ""):
            texts[idx] = TextItem(
                self_ref=item.self_ref,
                parent=item.parent,
                children=item.children,
                content_layer=item.content_layer,
                label=DocItemLabel.TEXT,
                prov=item.prov,
                orig="",
                text=_REDACTED_FORMULA_PLACEHOLDER,
            )
    return True


def _sync_docling_title(doc: Any, title: str) -> None:
    """Update the leading TitleItem on ``doc`` to the canonical display title."""
    texts = getattr(doc, "texts", None)
    if not isinstance(texts, list):
        return
    try:
        from docling_core.types.doc import DocItemLabel
    except ImportError:
        return
    for item in texts:
        if getattr(item, "label", None) == DocItemLabel.TITLE:
            item.text = title
            return
        if getattr(item, "label", None) == DocItemLabel.SECTION_HEADER:
            return


def _recover_flattened_formulas(doc: Any, markdown: str) -> str:
    """Replace Docling's undecoded formula placeholders with a clear redacted marker."""
    del doc
    if _DOCLING_FORMULA_PLACEHOLDER not in markdown:
        return markdown
    return markdown.replace(_DOCLING_FORMULA_PLACEHOLDER, _REDACTED_FORMULA_PLACEHOLDER)


def _convert_pdf_with_docling_standard(path: Path) -> ConversionResult:
    """Convert a PDF to Markdown via Docling's classical (non-VLM) pipeline.

    Runs the layout model + OCR (RapidOCR by default) + table structure
    (TableFormer). No VLM is loaded. The Docling ``DocumentConverter`` singleton
    is built lazily on first use (see ``lifespan.get_docling_converter``); models
    download on the first conversion if not pre-cached under
    ``DOCLING_ARTIFACTS_PATH``.

    The 50MB upload limit and ``DOCUMENT_DOCLING_TIMEOUT`` bound resource use on
    huge PDFs. For table-heavy or complex-layout documents where Markdown table
    fidelity is poor, ``llm_api`` mode is the higher-accuracy escape hatch.
    """
    from docling.datamodel.base_models import ConversionStatus, FailureCategory

    from ..api.lifespan import get_docling_converter

    converter = get_docling_converter()
    if converter is None:
        raise ImportError(
            "Docling standard parsing dependencies are missing. "
            "Reinstall with `pip install -r requirements.txt`."
        )

    settings = get_settings()
    result = converter.convert(
        source=str(path),
        max_file_size=settings.DOCUMENT_DOCLING_MAX_FILE_BYTES,
    )

    if result.status == ConversionStatus.PARTIAL_SUCCESS:
        timeout_detail = next(
            (
                err.error_message
                for err in result.errors
                if err.category == FailureCategory.TIMEOUT
            ),
            None,
        )
        if timeout_detail:
            raise ValueError(
                f"Standard mode timed out while converting this PDF: {timeout_detail}. "
                "Reduce the page count, increase the timeout in Settings "
                "(DOCUMENT_DOCLING_TIMEOUT), or switch to LLM API mode."
            )
        details = "; ".join(
            err.error_message for err in result.errors if err.error_message
        )
        raise ValueError(
            f"Standard mode could only convert this PDF partially: {details}. "
            "Check the server logs or switch to LLM API mode."
        )

    doc = result.document
    recovered_in_place = _recover_docling_formulas_in_place(doc)
    markdown = doc.export_to_markdown()
    if not recovered_in_place:
        markdown = _recover_flattened_formulas(doc, markdown)
    page_count = len(list(doc.pages))
    warnings: list[str] = []
    if not markdown.strip():
        warnings.append(
            "No text was extracted from any page. The PDF may be empty or "
            "password-protected — try llm_api mode for higher accuracy."
        )
    else:
        # Scanned-doc heuristic: if most pages have no native text layer, the
        # extracted text came from OCR and may be degraded. Best-effort — a
        # probe failure must never fail an otherwise successful conversion.
        try:
            coverage = _native_text_coverage(path)
        except Exception:
            logger.warning("Native text layer probe failed for {}", path.name)
            coverage = 1.0
        if coverage < _SCANNED_PAGE_FRACTION_THRESHOLD:
            scanned_pct = round((1 - coverage) * 100)
            warnings.append(
                f"This document appears to be scanned ({scanned_pct}% of pages have "
                "no native text layer). Text was recovered via OCR and may contain "
                "errors or gaps — consider re-uploading with llm_api mode for "
                "higher accuracy."
            )
    docling_ast = doc if hasattr(doc, "export_to_dict") else None
    return ConversionResult(
        markdown,
        page_count=page_count,
        warnings=warnings,
        docling_document=docling_ast,
    )


def _resolve_llm_provider() -> dict[str, Any]:
    """Determine which LLM provider and model to use for high-accuracy PDF conversion.

    Reuses get_llm_settings() which auto-detects from DB settings or .env:
      - Gemini if GEMINI_API_KEY is set (preferred when both keys are present)
      - OpenAI-compatible if OPENAI_API_KEY is set

    Returns a dict with keys: provider, api_key, model, url, available.
    """
    llm_settings = get_llm_settings()
    provider = llm_settings.get("provider")
    api_key = llm_settings.get("api_key")

    if provider == "gemini" and api_key:
        model = llm_settings.get("model_main") or "gemini-3.8-flash"
        return {
            "provider": "gemini",
            "api_key": api_key,
            "model": model,
            "url": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
            "available": True,
        }

    if provider == "openai_compatible" and api_key:
        base_url = llm_settings.get("base_url") or "https://api.openai.com/v1"
        if not base_url.endswith("/chat/completions"):
            base_url = base_url.rstrip("/") + "/chat/completions"
        model = llm_settings.get("model_main") or "gpt-6-luna"
        return {
            "provider": "openai",
            "api_key": api_key,
            "model": model,
            "url": base_url,
            "available": True,
        }

    return {
        "provider": None,
        "api_key": None,
        "model": None,
        "url": None,
        "available": False,
    }


def _docling_available() -> bool:
    """Best-effort probe: is Docling importable right now?

    Checks the top-level package only — the OCR engine extras (rapidocr/tesseract/
    onnxtr) are validated lazily on first conversion. This keeps the capability
    probe cheap and avoids importing heavy model deps on every /conversion-info call.
    """
    try:
        import docling  # noqa: F401
    except Exception:
        return False
    return True


def get_conversion_capabilities() -> dict[str, Any]:
    """Return the availability, resolved model, and metadata for each conversion mode.

    Used by the /v1/documents/conversion-info endpoint so the frontend can
    show which provider/model will be used, estimated cost, privacy implications,
    and disable unavailable modes.

    Each mode dict contains:
        available: bool        — whether this mode can be used right now
        model: str|None        — resolved model name
        provider: str|None     — resolved provider name (llm_api only)
        cost_per_page: str     — human-readable cost estimate per PDF page
        privacy: str           — "local" (no data leaves machine) or "external" (sent to API)
        speed: str             — "fast", "medium", "slow", or "very_slow"
        experimental: bool     — whether this mode is advanced/experimental
    """
    settings = get_settings()
    llm = _resolve_llm_provider()

    # Cost estimates (verified October 2026):
    #   Gemini 3.8 Flash:  $0.825/M input, $4.125/M output → ~$0.004/page
    #   GPT-6 Luna:        $0.10/M input, $0.50/M output → ~$0.001/page
    llm_cost = "~$0.001-0.004 per page (model-dependent)" if llm["available"] else "—"

    # ponytail: surface the server's actual upload constraints so the frontend
    # doesn't have to hardcode a parallel list. Single source of truth.
    allowed_extensions = sorted(
        ext.strip().lower()
        for ext in settings.DOCUMENT_ALLOWED_EXTENSIONS.split(",")
        if ext.strip()
    )

    # Standard mode is handled by the ingest worker in worker-dispatch
    # deployments, even if the query-only app container does not have Docling
    # installed. For in-process deployments it is only available when Docling is
    # importable in the same process.
    standard_available = (
        settings.INGESTION_DISPATCH == "worker" or _docling_available()
    )

    return {
        "standard": {
            "available": standard_available,
            "model": "docling-standard-classical",
            "provider": "docling",
            "cost_per_page": "Free",
            "privacy": "local",
            "speed": "fast",
            "experimental": False,
        },
        "llm_api": {
            "available": llm["available"],
            "provider": llm["provider"],
            "model": llm["model"],
            "cost_per_page": llm_cost,
            "privacy": "external",
            "speed": "medium",
            "experimental": False,
            "conversion_prompt": settings.DOCUMENT_LLM_CONVERSION_PROMPT,
        },
        "upload_limits": {
            "allowed_extensions": allowed_extensions,
            "max_bytes": int(settings.DOCUMENT_UPLOAD_MAX_BYTES),
        },
    }


async def _convert_pdf_with_llm_api(path: Path) -> ConversionResult:
    """High-accuracy PDF conversion via direct HTTP call to an OpenAI-compatible endpoint.

    Renders each PDF page to a PNG image via PyMuPDF at the configured DPI, then
    sends the image as base64 to the configured LLM provider (Gemini or OpenAI)
    with the conversion prompt. Reuses ``DOCUMENT_LLM_CONVERSION_PROMPT``,
    ``DOCUMENT_LLM_CONVERSION_CONCURRENCY``, and
    ``DOCUMENT_LLM_CONVERSION_MAX_RETRIES`` settings.

    The HTTP call is made directly via ``httpx`` with tenacity retry on 429/5xx.
    """
    import fitz
    import httpx
    from tenacity import (
        retry,
        retry_if_exception_type,
        stop_after_attempt,
        wait_exponential,
    )

    settings = get_settings()
    provider_info = _resolve_llm_provider()
    if not provider_info["available"]:
        raise ValueError(
            "High-accuracy AI conversion requires a configured LLM provider. "
            "Set up Gemini or OpenAI via Settings or .env."
        )

    url = provider_info["url"]
    api_key = provider_info["api_key"]
    model = provider_info["model"]
    prompt = settings.DOCUMENT_LLM_CONVERSION_PROMPT
    concurrency = settings.DOCUMENT_LLM_CONVERSION_CONCURRENCY
    max_retries = settings.DOCUMENT_LLM_CONVERSION_MAX_RETRIES

    dpi = settings.DOCUMENT_PDF_RENDER_DPI
    zoom = dpi / 72.0

    def _get_page_count(pdf_path: Path) -> int:
        with fitz.open(str(pdf_path)) as doc:
            return len(doc)

    def _render_page_b64(pdf_path: Path, page_idx: int) -> str:
        matrix = fitz.Matrix(zoom, zoom)
        with fitz.open(str(pdf_path)) as doc:
            pix = doc[page_idx].get_pixmap(matrix=matrix, alpha=False)
            png_bytes = pix.tobytes("png")
        return base64.b64encode(png_bytes).decode("ascii")

    page_count = await asyncio.to_thread(_get_page_count, path)

    @retry(
        retry=retry_if_exception_type((httpx.HTTPStatusError, httpx.TransportError)),
        stop=stop_after_attempt(max_retries + 1),
        wait=wait_exponential(multiplier=5, min=5, max=120),
        reraise=True,
    )
    async def _convert_page(client: httpx.AsyncClient, img_b64: str) -> str:
        # Reasoning models (GPT-5.x/6.x, o1/o3/o4, gemini-3.x) reject
        # temperature and max_tokens — detect by model name and adapt.
        lower_model = (model or "").lower()
        bare_model = lower_model.rsplit("/", 1)[-1]
        is_reasoning = any(bare_model.startswith(p) for p in ("gpt-5", "gpt-6", "o1", "o3", "o4", "gemini-3"))
        payload: dict[str, Any] = {
            "model": model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/png;base64,{img_b64}"},
                        },
                    ],
                }
            ],
        }
        if is_reasoning:
            payload["max_completion_tokens"] = 8192
        else:
            payload["max_tokens"] = 8192
            payload["temperature"] = 0.0
        resp = await client.post(url, json=payload, timeout=120)
        status = resp.status_code
        # 429 and 5xx are retried by tenacity (raise HTTPStatusError).
        # 401/403 and other 4xx fail fast (raise ValueError — not retried).
        if status == 429 or 500 <= status < 600:
            resp.raise_for_status()
        if status in (401, 403):
            raise ValueError("API key is invalid or expired. Update it in Settings and try again.")
        if 400 <= status < 500:
            raise ValueError(f"The AI provider returned an error (HTTP {status}). Check the API key and server logs.")
        data = resp.json()
        return _extract_llm_choice_text(data)

    pages: list[str] = []
    warnings: list[str] = []
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(headers=headers) as client:
        sem = asyncio.Semaphore(concurrency)

        async def _bounded(page_idx: int) -> str:
            async with sem:
                img_b64 = await asyncio.to_thread(_render_page_b64, path, page_idx)
                return await _convert_page(client, img_b64)

        results = await asyncio.gather(
            *(_bounded(i) for i in range(page_count)),
            return_exceptions=True,
        )

    for idx, result in enumerate(results):
        if isinstance(result, Exception):
            # Extract HTTP status + body for HTTPStatusError so the user can
            # tell rate-limiting (429) from auth (401/403) from server errors (5xx).
            detail = type(result).__name__
            if isinstance(result, httpx.HTTPStatusError):
                resp = result.response
                body_preview = (resp.text or "")[:300]
                detail = f"HTTP {resp.status_code} — {body_preview}"
            logger.warning("llm_api conversion failed on page {} ({})", idx + 1, detail)
            warnings.append(f"Page {idx + 1}: AI conversion failed ({detail}). Text may be missing.")
        elif result and result.strip():
            pages.append(result.strip())

    warning = (
        f"Converted with {provider_info['provider']} ({provider_info['model']}). "
        "Review the text if the PDF contains sensitive or complex content."
    )
    warnings.append(warning)
    if not pages:
        warnings.append("No text was extracted from any page. The PDF may be empty or the API may have returned empty responses.")
    return ConversionResult("\n\n---\n\n".join(pages), page_count=page_count, warnings=warnings)


def _extract_llm_choice_text(data: dict[str, Any]) -> str:
    """Extract the text content from an OpenAI-compatible chat completion response."""
    choices = data.get("choices") or []
    if not choices:
        return ""
    message = choices[0].get("message") or {}
    content = message.get("content")
    if isinstance(content, str):
        return content
    # Some providers return content as a list of content parts
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                parts.append(part.get("text", ""))
        return "\n".join(parts)
    return ""


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return path.read_text(encoding="latin-1")
