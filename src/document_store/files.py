"""Filesystem I/O for converted markdown and metadata sidecars.

Thin helpers around the on-disk artifacts produced during ingestion: reading
the converted markdown back for indexing, writing the JSON metadata sidecar
used for debugging, and removing both when a document is deleted.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from loguru import logger

from .models import DocumentRecord
from .schema import document_root


def read_markdown(record: DocumentRecord) -> str:
    if not record.converted_path:
        raise FileNotFoundError("Converted text is not ready")
    path = Path(record.converted_path)
    if not path.exists():
        raise FileNotFoundError("Converted text is not available")
    return path.read_text(encoding="utf-8")


def _atomic_write_text(path: Path, content: str) -> None:
    """Write ``content`` to ``path`` atomically using a temp file + os.replace.

    A crash or power loss during the write leaves the original file (if any)
    untouched and the temp file can be cleaned up on the next operation.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(temp_path, path)
    except Exception:
        try:
            os.unlink(temp_path)
        except FileNotFoundError:
            pass
        raise


def row_data_path(record: DocumentRecord) -> Path:
    return document_root() / "rows" / f"{record.id}.json"


def write_row_data_file(
    record: DocumentRecord,
    row_records: list[dict[str, Any]],
    *,
    truncated: bool = False,
) -> Path:
    path = row_data_path(record)
    _atomic_write_text(
        path,
        json.dumps({"rows": row_records, "truncated": truncated}, ensure_ascii=False),
    )
    return path


def read_row_data_file(record: DocumentRecord) -> tuple[list[dict[str, Any]], bool]:
    """Return ``(row_records, truncated)`` from the row sidecar.

    ``truncated`` is True when the source file exceeded the ingestion row
    limit, so the rows are a prefix of the dataset rather than the whole
    thing. Sidecars written before the flag existed are plain JSON lists;
    they predate truncation tracking and read as ``(rows, False)``.
    """
    path = row_data_path(record)
    if not path.exists():
        return [], False
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, list):
        return data, False
    return data.get("rows", []), bool(data.get("truncated"))


def docling_doc_path(record: DocumentRecord) -> Path:
    return document_root() / "docling" / f"{record.id}.json"


def write_docling_document(record: DocumentRecord, doc: Any) -> Path | None:
    if doc is None or not hasattr(doc, "export_to_dict"):
        return None
    path = docling_doc_path(record)
    _atomic_write_text(path, json.dumps(doc.export_to_dict(), ensure_ascii=False))
    return path


def read_docling_document(record: DocumentRecord) -> Any | None:
    path = docling_doc_path(record)
    if not path.exists():
        return None
    try:
        from docling_core.types.doc import DoclingDocument

        return DoclingDocument.load_from_json(path)
    except Exception as exc:
        logger.debug("Could not load Docling JSON sidecar for {}: {}", record.id, exc)
        return None


def write_metadata_file(record: DocumentRecord) -> None:
    root = document_root()
    metadata_path = root / "metadata" / f"{record.id}.json"
    _atomic_write_text(metadata_path, json.dumps(record.to_api(), indent=2))


def remove_document_files(record: DocumentRecord) -> None:
    for value in (record.original_path, record.converted_path):
        if value:
            Path(value).unlink(missing_ok=True)
    root = document_root()
    (root / "metadata" / f"{record.id}.json").unlink(missing_ok=True)
    row_data_path(record).unlink(missing_ok=True)
    docling_doc_path(record).unlink(missing_ok=True)
