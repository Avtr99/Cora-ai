"""Tests for the document store indexer and chunk header logic."""
from __future__ import annotations


def test_row_canonical_id_uses_only_known_identifier_columns(make_record):
    from src.document_store.indexer import _row_canonical_id

    record = make_record(id="doc_1")
    assert _row_canonical_id(record, 4, {"Grid": "grid-1"}) == "doc_1:4"
    assert _row_canonical_id(record, 4, {"Project ID": "VCS1"}) == "doc_1:VCS1"


def test_build_chunk_header_prefers_title(make_record):
    from src.document_store.indexer import _build_chunk_header

    record = make_record(title="VM0048: Monitoring", document_id="VM0048")
    assert _build_chunk_header(record) == "VM0048: Monitoring"


def test_build_chunk_header_uses_title_as_is_without_duplicating_document_id(make_record):
    """If the title already contains the document ID, _build_chunk_header uses
    it as-is and does not synthesize a duplicate "doc_id: title" string."""
    from src.document_store.indexer import _build_chunk_header

    record = make_record(title="VM0048: Monitoring", document_id="VM0048")
    header = _build_chunk_header(record)
    assert header == "VM0048: Monitoring"
    assert "VM0048: VM0048" not in header


def test_build_chunk_header_falls_back_to_original_filename(make_record):
    from src.document_store.indexer import _build_chunk_header

    record = make_record(title=None, original_filename="VM0048.pdf", document_id="VM0048")
    assert _build_chunk_header(record) == "VM0048.pdf"


def test_build_chunk_header_returns_empty_when_no_source(make_record):
    from src.document_store.indexer import _build_chunk_header

    record = make_record(title=None, original_filename=None)
    assert _build_chunk_header(record) == ""


def test_chunk_markdown_prepends_header_to_headingless_markdown_chunks(document_store_env, monkeypatch, make_record):
    """Heading-less markdown gets the record title prepended so every chunk
    keeps its document identity."""
    from src.config import reset_settings_singleton
    from src.document_store.indexer import chunk_markdown

    monkeypatch.setenv("CHUNK_SIZE", "60")
    reset_settings_singleton()

    record = make_record(
        title="VM0048: Monitoring",
        document_id="VM0048",
        original_filename="VM0048.pdf",
        converted_path="/tmp/VM0048.md",
    )
    text = (
        "Section one has enough words to make a whole chunk of its own. " * 3
        + "\n\n"
        + "Section two has enough words to make a second chunk. " * 4
    )

    monkeypatch.setattr("src.document_store.indexer.read_markdown", lambda r: text)
    monkeypatch.setattr("src.document_store.indexer.read_row_data_file", lambda r: ([], False))

    chunks = chunk_markdown(record)
    assert len(chunks) >= 2
    for chunk in chunks:
        assert chunk.page_content.startswith("VM0048: Monitoring\n\n"), chunk.page_content[:80]
        assert chunk.metadata["title"] == "VM0048: Monitoring"
        assert chunk.metadata["doc_store_id"] == "doc_test"


def test_chunk_markdown_heading_context_comes_from_structure(document_store_env, monkeypatch, make_record):
    """Headed chunks carry their heading ancestry (title + section path) via
    contextualize() — no manual prepend, and the path lands in the ``section``
    metadata that citations already read."""
    from src.config import reset_settings_singleton
    from src.document_store.indexer import chunk_markdown

    monkeypatch.setenv("CHUNK_SIZE", "2000")
    reset_settings_singleton()

    record = make_record(
        title="VM0048: Monitoring",
        document_id="VM0048",
        original_filename="VM0048.pdf",
        converted_path="/tmp/VM0048.md",
    )
    text = (
        "# VM0048: Monitoring\n\n"
        "## Scope\n\n"
        "Scope prose that says enough words to matter. " * 4
        + "\n\n## Baseline\n\n"
        + "Baseline prose describing the baseline scenario. " * 4
    )

    monkeypatch.setattr("src.document_store.indexer.read_markdown", lambda r: text)
    monkeypatch.setattr("src.document_store.indexer.read_row_data_file", lambda r: ([], False))

    chunks = chunk_markdown(record)
    assert chunks
    # Every chunk is anchored by the document title heading.
    for chunk in chunks:
        assert "VM0048: Monitoring" in chunk.page_content
    # Section path is recorded; at least one chunk sits under a subsection.
    sections = [c.metadata["section"] for c in chunks if c.metadata.get("section")]
    assert any("Scope" in s or "Baseline" in s for s in sections)


def test_chunk_markdown_keeps_tables_intact(document_store_env, monkeypatch, make_record):
    """A large pipe table is chunked as a typed TableItem — no chunk may be a
    bare separator/row fragment, and table chunks keep heading context."""
    from src.config import reset_settings_singleton
    from src.document_store.indexer import chunk_markdown

    monkeypatch.setenv("CHUNK_SIZE", "300")
    reset_settings_singleton()

    record = make_record(
        title="VM0015: Avoided Deforestation",
        document_id="VM0015",
        original_filename="VM0015.pdf",
        converted_path="/tmp/VM0015.md",
    )
    rows = "\n".join(f"| parameter {i} | unit {i} | value {i} |" for i in range(40))
    text = (
        "# VM0015: Avoided Deforestation\n\n"
        "## Parameters\n\n"
        "Table 1: Parameters used in the methodology\n\n"
        "| Parameter | Unit | Value |\n"
        "|---|---|---|\n"
        f"{rows}\n"
    )

    monkeypatch.setattr("src.document_store.indexer.read_markdown", lambda r: text)
    monkeypatch.setattr("src.document_store.indexer.read_row_data_file", lambda r: ([], False))

    chunks = chunk_markdown(record)
    assert chunks
    for chunk in chunks:
        body = chunk.page_content
        # No chunk may consist solely of separator/pipe-decoration lines.
        nonblank = [ln for ln in body.splitlines() if ln.strip()]
        assert not all(set(ln.strip()) <= set("|-: ") for ln in nonblank), body[:120]


def test_chunk_markdown_populates_methodology_codes(document_store_env, monkeypatch, make_record):
    """methodology_codes are still detected over the title + content."""
    from src.config import reset_settings_singleton
    from src.document_store.indexer import chunk_markdown

    monkeypatch.setenv("CHUNK_SIZE", "2000")
    reset_settings_singleton()

    record = make_record(
        title="VM0048: Monitoring",
        document_id="VM0048",
        original_filename="VM0048.pdf",
        converted_path="/tmp/VM0048.md",
    )
    text = "# VM0048: Monitoring\n\nBody text discussing VM0048 requirements. " * 5

    monkeypatch.setattr("src.document_store.indexer.read_markdown", lambda r: text)
    monkeypatch.setattr("src.document_store.indexer.read_row_data_file", lambda r: ([], False))

    chunks = chunk_markdown(record)
    assert chunks
    assert any("VM0048" in (c.metadata.get("methodology_codes") or []) for c in chunks)


def test_chunk_markdown_prepends_header_to_dataset_rows(monkeypatch, make_record):
    from src.document_store.indexer import chunk_markdown

    record = make_record(
        title="VM0048: Monitoring",
        document_id="VM0048",
        original_filename="VM0048.json",
        extension=".json",
        converted_path="/tmp/VM0048.md",
    )
    rows = [
        {"Project ID": "P1", "Name": "one"},
        {"Project ID": "P2", "Name": "two"},
    ]

    monkeypatch.setattr("src.document_store.indexer.read_markdown", lambda r: "")
    monkeypatch.setattr("src.document_store.indexer.read_row_data_file", lambda r: (rows, False))

    chunks = chunk_markdown(record)
    assert len(chunks) == 2
    for chunk in chunks:
        assert chunk.page_content.startswith("VM0048: Monitoring\n\n")
        assert chunk.metadata["title"] == "VM0048: Monitoring"


def test_chunk_markdown_marks_truncated_dataset_rows(monkeypatch, make_record):
    """When the row sidecar says the source file was cut at the ingestion row
    limit, every dataset chunk carries dataset_truncated so the structured
    retrieval path reports counts as lower bounds."""
    from src.document_store.indexer import chunk_markdown

    record = make_record(
        title="VM0048: Monitoring",
        document_id="VM0048",
        original_filename="VM0048.csv",
        extension=".csv",
        converted_path="/tmp/VM0048.md",
    )
    rows = [{"Project ID": "P1", "Name": "one"}]

    monkeypatch.setattr("src.document_store.indexer.read_markdown", lambda r: "")
    monkeypatch.setattr("src.document_store.indexer.read_row_data_file", lambda r: (rows, True))

    chunks = chunk_markdown(record)
    assert len(chunks) == 1
    assert chunks[0].metadata["dataset_truncated"] is True


def test_row_data_file_round_trip_preserves_truncated_flag(document_store_env, make_record):
    """The row sidecar persists the truncation flag alongside the records, and
    legacy plain-list sidecars read back as untruncated."""
    import json

    from src.document_store.files import (
        read_row_data_file,
        row_data_path,
        write_row_data_file,
    )

    record = make_record()
    rows = [{"Project ID": "P1"}]

    write_row_data_file(record, rows, truncated=True)
    assert read_row_data_file(record) == (rows, True)

    write_row_data_file(record, rows, truncated=False)
    assert read_row_data_file(record) == (rows, False)

    # Legacy sidecar format: a bare list with no truncation metadata.
    row_data_path(record).write_text(json.dumps(rows), encoding="utf-8")
    assert read_row_data_file(record) == (rows, False)


def test_chunk_markdown_first_chunk_keeps_existing_heading(document_store_env, monkeypatch, make_record):
    from src.config import reset_settings_singleton
    from src.document_store.indexer import chunk_markdown

    monkeypatch.setenv("CHUNK_SIZE", "100")
    reset_settings_singleton()

    record = make_record(
        title="VM0048: Monitoring",
        document_id="VM0048",
        original_filename="VM0048.pdf",
        converted_path="/tmp/VM0048.md",
    )
    text = "# VM0048: Monitoring\n\nSome body text that is long enough to survive chunking. " * 5

    monkeypatch.setattr("src.document_store.indexer.read_markdown", lambda r: text)
    monkeypatch.setattr("src.document_store.indexer.read_row_data_file", lambda r: ([], False))

    chunks = chunk_markdown(record)
    assert chunks
    first = chunks[0].page_content
    # The title heading anchors the chunk via contextualize() — rendered as
    # heading text, not raw markdown syntax.
    assert "VM0048: Monitoring" in first


def test_chunk_markdown_skips_header_when_no_source(document_store_env, monkeypatch, make_record):
    """When both title and original_filename are empty, the heading-less
    fallback is a no-op and chunks keep their original page_content."""
    from src.config import reset_settings_singleton
    from src.document_store.indexer import chunk_markdown

    monkeypatch.setenv("CHUNK_SIZE", "100")
    reset_settings_singleton()

    record = make_record(
        title=None,
        original_filename="",
        document_id=None,
        converted_path="/tmp/none.md",
    )
    text = "Body text that is long enough to survive chunking. " * 5

    monkeypatch.setattr("src.document_store.indexer.read_markdown", lambda r: text)
    monkeypatch.setattr("src.document_store.indexer.read_row_data_file", lambda r: ([], False))

    chunks = chunk_markdown(record)
    assert chunks
    for chunk in chunks:
        assert not chunk.page_content.startswith("\n\n")
        assert "Body text" in chunk.page_content


def test_chunk_markdown_empty_text_returns_no_chunks(document_store_env, monkeypatch, make_record):
    """An empty converted markdown yields zero chunks instead of a failed
    parse."""
    from src.document_store.indexer import chunk_markdown

    record = make_record(converted_path="/tmp/empty.md")
    monkeypatch.setattr("src.document_store.indexer.read_markdown", lambda r: "")
    monkeypatch.setattr("src.document_store.indexer.read_row_data_file", lambda r: ([], False))

    assert chunk_markdown(record) == []


def test_chunk_markdown_malformed_markdown_still_chunks(document_store_env, monkeypatch, make_record):
    """Malformed markdown (unclosed fence swallowing a table) must not crash
    or lose the content — it degrades to bounded literal-text chunks."""
    from src.document_store.indexer import chunk_markdown

    record = make_record(
        title="Doc",
        original_filename="doc.pdf",
        converted_path="/tmp/doc.md",
    )
    text = "# Doc\n\n```python\nunclosed code\n\n| a | b |\n|---|\n| 1 | 2\n\n---\n\ntail"

    monkeypatch.setattr("src.document_store.indexer.read_markdown", lambda r: text)
    monkeypatch.setattr("src.document_store.indexer.read_row_data_file", lambda r: ([], False))

    chunks = chunk_markdown(record)
    assert chunks
    assert any("unclosed code" in c.page_content for c in chunks)


def test_chunk_markdown_direct_docling_ast_preserves_page_number_and_formulas(
    document_store_env, monkeypatch, make_record
):
    """Direct DoclingDocument pass-through and JSON sidecar roundtrip skip
    Markdown re-parsing, preserve PDF page_number provenance, and emit hedged
    formulas without LaTeX $$ wrapping."""
    import pytest

    pytest.importorskip("docling_core.types.doc")
    from docling_core.types.doc import BoundingBox, DocItemLabel, DoclingDocument, ProvenanceItem

    from src.document_store.converter import (
        ConversionResult,
        _recover_docling_formulas_in_place,
        _sync_docling_title,
    )
    from src.document_store.files import write_docling_document
    from src.document_store.indexer import chunk_markdown

    doc = DoclingDocument(name="vm0048")
    p3 = ProvenanceItem(page_no=3, bbox=BoundingBox(l=0, t=0, r=50, b=50), charspan=(0, 10))
    p7 = ProvenanceItem(page_no=7, bbox=BoundingBox(l=0, t=0, r=50, b=50), charspan=(0, 10))
    doc.add_title(text="Placeholder", prov=p3)
    doc.add_heading(text="8.1 Baseline", level=1, prov=p3)
    doc.add_text(label=DocItemLabel.PARAGRAPH, text="Baseline calculation rules.", prov=p3)
    doc.add_formula(orig="BLR y = 0.25", text="", prov=p7)

    assert _recover_docling_formulas_in_place(doc) is True
    _sync_docling_title(doc, "VM0048: Reducing Emissions")

    record = make_record(
        id="doc_ast",
        title="VM0048: Reducing Emissions",
        document_id="VM0048",
        original_filename="VM0048.pdf",
    )
    monkeypatch.setattr(
        "src.document_store.indexer.read_markdown",
        lambda r: (_ for _ in ()).throw(AssertionError("read_markdown should not be called")),
    )

    conv = ConversionResult(markdown="# unused", page_count=10, docling_document=doc)
    chunks_direct = chunk_markdown(record, conversion_result=conv)
    assert chunks_direct
    joined = "\n".join(c.page_content for c in chunks_direct)
    assert "VM0048: Reducing Emissions" in joined
    assert "[Formula: omitted in Standard mode. See original PDF or use LLM API mode.]" in joined
    assert "BLR y = 0.25" not in joined
    assert "$$[Formula" not in joined
    assert chunks_direct[0].metadata.get("page_number") == 3

    # Reindex path: no in-memory ConversionResult, loads from JSON sidecar.
    write_docling_document(record, doc)
    chunks_sidecar = chunk_markdown(record)
    assert [c.page_content for c in chunks_sidecar] == [c.page_content for c in chunks_direct]
    assert [c.metadata.get("page_number") for c in chunks_sidecar] == [
        c.metadata.get("page_number") for c in chunks_direct
    ]


def test_stale_docling_sidecar_cleared_and_ignored_in_llm_api_mode(
    document_store_env, make_record
):
    """Re-writing converted markdown without a Docling AST removes any stale
    sidecar, and llm_api records always chunk from markdown rather than a
    leftover standard-mode sidecar."""
    from src.document_store.converter import ConversionResult, write_converted_markdown
    from src.document_store.files import docling_doc_path
    from src.document_store.indexer import chunk_markdown
    from src.document_store.storage import document_root, ensure_document_store_tables, insert_document

    ensure_document_store_tables()
    converted_path = document_root() / "converted" / "doc_stale_sidecar.md"
    record = make_record(
        id="doc_stale_sidecar",
        title="LLM Reconverted",
        conversion_mode="llm_api",
        original_filename="sample.pdf",
        converted_path=str(converted_path),
    )
    insert_document(record)
    sidecar = docling_doc_path(record)
    sidecar.write_text('{"stale": true}', encoding="utf-8")
    assert sidecar.exists()

    # Even if a stale sidecar existed on disk, llm_api mode ignores it.
    converted_path.write_text("# LLM Reconverted\n\nFresh llm_api text.\n", encoding="utf-8")
    chunks = chunk_markdown(record)
    assert any("Fresh llm_api text." in c.page_content for c in chunks)

    # Writing non-Docling ConversionResult unlinks the stale sidecar.
    write_converted_markdown(record, ConversionResult("# LLM Reconverted\n\nUpdated text.\n"))
    assert not sidecar.exists()
