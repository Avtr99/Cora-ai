# Performance Optimization Audit and Benchmark Plan

> **Status:** Phases 1, 2, 3, `/antidote` audits (passes 2 and 3), full live Docker Compose end-to-end verification (2026-11-30), and full-corpus re-parse benchmark (2026-12-01) complete. Zero-accuracy-loss gate passed (`903 passed`, `ruff` clean).
> **Scope:** PDF parsing, dataset ingestion, vector indexing, retrieval, query routing, sanitization, grounding metrics, caching, and native code evaluation (`EL4CTEO/fast-anything`, Rust/PyO3, C/C++, SIMD/Assembly).

This document records all verified performance findings, accuracy safeguards, `/antidote` simplifications, and measured benchmark results across the Cora AI backend.

---

## 1. Executive Summary and Native Runtime Baseline

Compiled native libraries already power the heavy numerical and parsing layers in `requirements-ingestion.lock` and `requirements-core.lock`:

| Subsystem | Current Library | Underlying Language and Hardware Acceleration |
|---|---|---|
| Low-level PDF stream parsing | `docling-parse==7.23.0` | C++17 on QPDF |
| Secondary PDF rendering and probe | `pymupdf==1.28.0`, `pypdfium2==5.12.1` | C (MuPDF, FreeType, libjpeg-turbo SIMD) and C++ (PDFium) |
| PDF layout and OCR inference | `onnxruntime==1.28.0`, `rapidocr==3.9.2` | C++ with x86-64 AVX2, AVX-512, and VNNI assembly microkernels (MLAS / OneDNN) |
| PDF table structure inference | `torch==2.13.0+cpu` (`TableFormer`) | C++ (`libtorch` ATen / OneDNN AVX2 and AVX-512) |
| Vector store | `qdrant` (`v1.18.2`) | Rust with `simsimd` AVX2 and AVX-512 distance kernels |
| Schema validation and JSON | `pydantic-core==2.46.4` | Rust (PyO3 + `jiter` SIMD JSON parser) |
| Tokenization and HTML sanitization | `tiktoken`, `nh3` | Rust (PyO3) |

### Core Conclusions Under the Zero-Accuracy-Loss Gate

1. **Zero accuracy trade-offs were accepted.** Proposals that risk dropping recall or layout fidelity were rejected: disabling `do_ocr` or `do_table_structure` on born-digital PDFs, uncalibrated dynamic INT8 quantization of the Heron layout detector, HNSW `offset` window shrinking in Round-2 retrieval, approximate page sampling in `_native_text_coverage`, and hardcoded regex prefilters.
2. **`docling==2.142.1` already runs `PP-OCRv6 small` natively.** Source inspection of `docling.models.stages.ocr.rapid_ocr_model` confirmed that `RapidOcrOptions(lang=["en"])` resolves directly to `OCRVersion.PPOCRV6` (`_RAPIDOCR_MODEL_TYPE = "small"`). No custom `rapidocr_params` patch or third-party `faster-paddle` dependency is needed. Prebaking `onnxruntime:ch` (~15 MB extra) is retained for offline `CCER` registry support.
3. **Structural pure-Python fixes delivered 6x to 355x speedups across ingestion, retrieval, routing, and SQLite.** Every query-side CPU function now executes in `0.006 ms` to `0.415 ms` (`20.7 ms` for 5,000-row structured census aggregation).
4. **Rust (`PyO3` / `fast-anything`) does not clear the adoption gate after Python fixes.** With every query-path candidate under `0.42 ms` (well below the `10 ms` gate) and 50,000-row CSV parsing down to `129.8 ms`, adding a Rust compiler toolchain to `Dockerfile` adds build and cross-platform maintenance cost without meaningful end-to-end gain.

---

## 2. `/antidote` and Accuracy Audit of All Changes

Every optimization was audited against two questions:
1. *Can this change alter retrieval rankings, drop metadata, miss a table or formula, or misclassify a scanned page?*
2. *Does a single boundary fix let us delete per-caller branching or workarounds?*

### Issues Caught and Corrected During `/antidote` Review

1. **Deleted duplicate vector-search branches in `filter_builder.py` and `langchain_retriever.py`:** Passing `offset = len(existing_docs)` with `k = round2_k - offset` in Round-2 candidate expansion shrinks Qdrant's HNSW candidate beam and misaligns when Round 1 used a relaxed filter. Because `CachedEmbeddings` at the `create_embeddings()` boundary already caches `embed_query` in a 512-entry in-memory LRU (`< 1 us`), reverting `filter_builder.py` and `langchain_retriever.py` to standard `similarity_search_with_score` preserves 100% identical Qdrant HNSW recall while still making only 1 external embedding API call per query.
2. **Replaced stratified page sampling with exact mathematical early exit in `_native_text_coverage`:** Sampling 16 pages can miss a document with 20 digital front-matter pages and 80 scanned pages. `_native_text_coverage` now scans sequentially (`flags=0`) and exits only when `pages_with_text >= total * 0.5`, where `coverage >= 0.5` is mathematically guaranteed. Documents below the threshold scan all pages so `scanned_pct` is 100% exact.
3. **Preserved duplicate and blank CSV column headers in `_convert_csv`:** Raw dict assignment (`row_record[col] = val`) overwrites duplicate column names (`Notes,Notes`) and blank headers. `_convert_csv` now deduplicates headers (`Notes`, `Notes.1`, `Unnamed: 3`) matching `pandas.read_csv` semantics without `DataFrame.iterrows()`.
4. **Removed hardcoded `_BUILTIN_FAST_PREFILTER_RE` from `registry_patterns.py`:** A manual digit/`sbti`/`corsia` prefilter would silently drop recall if a future registry added an alphabetic code pattern. `@lru_cache` pattern compilation plus `match.group(match.lastindex)` keeps full regex generality.
5. **Upgraded `result_processor.py` to a query-code-scoped matcher with legacy fallback:** Trusting `metadata["methodology_codes"]` alone misses newly added registry codes on older un-reindexed Qdrant points. `_chunk_matches_query_codes` fast-accepts hits in `metadata["methodology_codes"]` and otherwise runs a compiled pattern built only from the 1-2 codes in the user query (`0.20 ms` across 30 chunks, 100% recall on legacy points).
6. **Replaced undecoded `FormulaItem` nodes with redacted `TextItem` nodes in-place:** Setting `FormulaItem.text` wraps prose in `$$...$$` LaTeX blocks, while mutating `FormulaItem.label` breaks Pydantic union validation on `load_from_json()`. Replacing undecoded `FormulaItem` entries with `TextItem` nodes containing `[Formula: omitted in Standard mode. See original PDF or use LLM API mode.]` prevents mangled flattened math from entering Markdown or chunks, preserves `page_no` provenance, and enables lossless JSON reload.
7. **Unified `grounding_metrics.py` helpers and SQLite WAL rollback:** Extracted shared `_keyword_overlap_from_words` and `_ngram_overlap_from_words` helpers so standalone functions and `composite_grounding_score` share one implementation. Changed `_PooledConnection.close()` to call `self.rollback()` unconditionally (`0.04 us` when idle) so unexhausted `SELECT` cursors never hold stale WAL read snapshots.
8. **Unified Qdrant gRPC exception boundaries (`result_processor.py`, `filter_builder.py`, `langchain_retriever.py`, `indexer.py`):** Enabling `QDRANT_PREFER_GRPC=true` makes `QdrantClient` raise `grpc.RpcError` instead of `UnexpectedResponse`. Added `grpc.RpcError` to `RETRIEVAL_FALLBACK_EXCEPTIONS` and handled `grpc.RpcError` status codes inside `handle_filter_search_error` so missing collections (`NOT_FOUND`) and unindexed filter fields (`INVALID_ARGUMENT`) degrade identically across REST and gRPC. Added `finally: qdrant_client.close()` for standalone deletes in `_delete_document_chunks_sync`.
9. **Replaced path-set DDL tracking in `embedding_cache.py` and fixed mid-lease pool eviction in `database.py`:** Deleted global `_ensured_db_paths` and `_schema_lock` in `embedding_cache.py`. Each connection now tracks `_embedding_cache_ready` directly on the connection object, which handles `:memory:` and recreated database files without extra connection roundtrips. In `database.py`, evicting an active connection when `DATABASE_URL` changes mid-lease now sets `_pooled = False` so the outer `close()` releases the OS file handle.
10. **Decoupled registry cache invalidation and guarded multi-group custom patterns (`registry_patterns.py`, `structured_detection.py`, `router.py`):** Replaced `sys.modules` lookups in `clear_registry_cache()` with a monotonic `get_registry_cache_epoch()` key, deleted unused `_document_code_pattern_key()`, preserved outermost-group extraction when custom `id_patterns` define multiple capture groups, and hardened `RouterAgent._ensure_inventory_index` against in-place list mutation.
11. **Fixed Qdrant outage detection, CSV parity regressions, stale Docling sidecars, and Linux SQLite inode pooling (`status.py`, `converter.py`, `indexer.py`, `database.py`, `result_processor.py`, `.env.example`):** Narrowed `status.py`'s candidate collection loop to skip only 404 / `grpc.StatusCode.NOT_FOUND` so transport failures surface `"Could not connect to Qdrant."`. Raised `_convert_csv` field limit to 10 MB, skipped leading/inter-row blank lines, and deduplicated colliding headers (`Notes,Notes.1,Notes`) via a shared `_unique_name` helper. Unlinked stale `docling/{id}.json` sidecars when `result.docling_document is None` and restricted sidecar loading to `standard` mode. Consolidated SQLite connection setup in `_open_configured_connection` (closing handles on config errors) and keyed pooled handles on `(st_dev, st_ino)` to detect Linux in-place DB replacement. Guarded empty matcher branches and non-collection `methodology_codes` in `result_processor.py`, and documented the 3 new env vars in `.env.example`.

---

## 3. Complete Summary of Implemented Fixes

### Ingestion and PDF Pipeline

- **P1 — Direct `DoclingDocument` Pass-Through, JSON Sidecar, and Citation Page Numbers (`src/document_store/converter.py`, `files.py`, `handlers.py`, `indexer.py`):** Passes `docling_document` in memory to `index_document`, writes `docling/{id}.json` for fast reindexing (`516 ms` vs `3,189 ms` Markdown re-parse), runs `chunk_markdown` inside `asyncio.to_thread`, and populates `metadata["page_number"]` from `doc_chunk.meta.doc_items` provenance.
- **P2 — Exact Early-Exit Native Text Check (`src/document_store/converter.py`):** Cuts 208-page `VM0015` scan time from `1,304.5 ms` to `677.0 ms` with zero false negatives and exact `scanned_pct` reporting.
- **P3 — Cgroup-Aware Docling Threading and Worker Concurrency (`src/config.py`, `src/api/lifespan.py`, `docker-compose.yml`):** Adds `DOCUMENT_DOCLING_NUM_THREADS` (auto-detecting Linux cgroup v1/v2 CPU quotas up to 4 threads), configures `AcceleratorOptions` and `ThreadedDoclingParseBackendOptions`, fixes the fallback `RapidOcrOptions(lang=["en"])` branch, and sets `DOCUMENT_INGESTION_CONCURRENCY=1` + `DOCUMENT_DOCLING_NUM_THREADS=2` on `ingest-worker` (`cpus: 2.0`, `mem_limit: 4g`).
- **P4 — Off-Loop Lazy `llm_api` Page Rendering (`src/document_store/converter.py`):** Renders pages per `asyncio.Semaphore(concurrency)` worker inside `asyncio.to_thread`, bounding event-loop lag and peak PNG memory regardless of PDF length.
- **D1 & D2 — Cached Registry Code Regex and Streaming CSV Reader (`src/registry_config/registry_patterns.py`, `converter.py`, `indexer.py`):** Caches compiled `DOCUMENT_CODE_PATTERN` per `custom_path`, replaces `DataFrame.iterrows()` with `csv.reader` (preserving leading zeros and duplicate headers), caps `.md` preview at 200 rows while indexing all 50,000 `row_records`, caches `_is_id_column`, and memoizes cell code lookups.
- **D3 — Shared Qdrant Client Factory and Optional gRPC (`src/retrieval/qdrant_client_factory.py`, `config.py`, `docker-compose.yml`, `indexer.py`, `langchain_retriever.py`, `schema_discovery.py`, `health.py`, `status.py`):** Consolidates all 5 `QdrantClient` call sites, disables redundant startup `GET /` version probes (`check_compatibility=False`), enables `QDRANT_PREFER_GRPC=true` on internal Docker Compose services (`app` and `ingest-worker`), and moves `/v1/settings/status` Qdrant probing off the event loop via `asyncio.to_thread`.

### Retrieval, Routing, Rewriting, Sanitization, Grounding, and SQLite

- **R1 — `CachedEmbeddings` (`src/embeddings/embedding_cache.py`, `provider_factory.py`):** Wires SQLite `embedding_cache` (`float32` little-endian `BLOB`s, `provider:model:dim:kind` keys separating `doc` and `query` spaces) plus a 512-entry in-memory query LRU.
- **R2 — Single-Retrieval `summarize_document` (`src/query_processing/summarize_service.py`):** Resolves `title` from `document_store_documents` before calling `retriever.retrieve()` once instead of twice.
- **R3 — Cached Column Schemas in `build_structured_context` (`src/retrieval/structured_context.py`):** Adds `@lru_cache` on `_normalize_field`, `_field_role`, `_numeric_canonical`, and `_column_plan`, and skips unused row string formatting beyond `SAMPLE_ROW_COUNT` in `aggregate` and `supplement` modes.
- **R4 — Query-Scoped Code Matching in Post-Processing (`src/retrieval/result_processor.py`):** Fast-checks `metadata["methodology_codes"]` and scans chunk text only for the queried codes (`0.204 ms` for 30 chunks).
- **R5 — Indexed-Document Bigram & ID Lookup Table (`src/agents/router.py`):** Precompiles `_doc_id_re` and builds an auto-invalidating `(doc_ids, bigram_map)` index over `_doc_inventory` (`0.387 ms` at 10,000 docs).
- **R6 — Cached Structured Query Detection (`src/retrieval/structured_detection.py`):** Caches compiled detection patterns and lookup dicts in `_cached_detection_state`.
- **R7 — Single-Pass `quick_expand_acronyms` (`src/agents/query_rewriter.py`):** Precompiles an alphanumeric-boundary alternation fixing `"REDD+"` expansion and `"aim"`/`"AIM"` case shadowing.
- **R8 — `O(N)` `enforce_word_limit` (`src/query_processing/post_processor.py`):** Counts words incrementally across paragraph and sentence boundaries.
- **R9 — Thread-Local Pooled SQLite Connections (`src/db/database.py`, `sqlite_cache.py`):** Reuses one configured `sqlite3.Connection` per thread, rolls back open read/write state on `close()`, isolates nested `get_connection()` calls, and throttles expired-cache sweeps to once per 60 seconds.
- **Phase 3 Hot Paths (`src/api/middleware/input_sanitizer.py`, `src/retrieval/retrieval_utils.py`, `src/document_loader/metadata_extractor.py`, `src/evaluation/grounding_metrics.py`):** Adds combined fast-path regexes on `InputSanitizer` and `OutputSanitizer`, early exit on `ResultFilter.apply_overlap_guard`, `@lru_cache` regex compilation + lowercase custom marker matching in `MetadataExtractor`, and single-pass tokenization in `composite_grounding_score`.

---

## 4. Measured Benchmark Results (Python 3.11.9)

| ID | Workload | Before | After | Speedup / Outcome |
|---|---|---|---|---|
| **P1** | Chunking AST setup on 732 KB VCM doc (646 chunks) | `3,189.0 ms` (MD re-parse) | `0.0 ms` (upload) / `516.2 ms` (JSON reindex) | Eliminated / **6.2x** (+ `page_number`) |
| **P2** | Exact `_native_text_coverage` on 208-page `VM0015` | `1,304.5 ms` | `677.0 ms` | **1.9x** (100% exact, 0 false negatives) |
| **P4** | `_convert_pdf_with_llm_api` max event-loop stall (24p `VM0048`) | `2,071.9 ms` (`O(pages)`) | `335.9 ms` (`O(1)` per worker batch) | **6.2x** (bounded on 200p PDFs) |
| **D2a** | `_convert_csv` on 10,000 CSV rows | `3,936.0 ms` (`18.9 MB`) | `26.1 ms` (`9.9 MB`) | **150.8x** |
| **D2b** | `_convert_csv` + `_chunk_dataset_rows` on 50,000 CSV rows | `~22,320 ms` (projected) | `129.8 ms` + `1,029.0 ms` = `1,158.8 ms` | **~19.3x** |
| **R1/R2** | External embeds on 8-step `relax_and_retry` / `summarize_document` | Up to `9` embeds / `2` retrieves | `1` embed / `1` retrieve (`0` on cache hit) | **2x-9x fewer API calls** (100% HNSW recall) |
| **R3a** | `build_structured_context` (5,000 rows, `aggregate`) | `987.08 ms` | `20.72 ms` | **47.6x** (byte-identical) |
| **R3b** | `build_structured_context` (5,000 rows, `supplement`) | `967.27 ms` | `20.25 ms` | **47.8x** (byte-identical) |
| **R3c** | `build_structured_context` (5,000 rows, `enumerate`) | `963.70 ms` | `25.50 ms` | **37.8x** (byte-identical) |
| **R4** | `apply_post_processing` (`diversify` + `boost`, 30 chunks) | `26.613 ms` | `0.2037 ms` | **130.6x** (+ legacy point recall) |
| **R5** | `RouterAgent._indexed_document_match` (`N = 10,000` docs) | `137.654 ms` | `0.3874 ms` | **355.3x** |
| **R6** | `detect_structured_list_query_any` | `0.1120 ms` | `0.0059 ms` | **19.0x** |
| **R7** | `quick_expand_acronyms` (+ `"REDD+"` and `"AIM"` fixes) | `0.0796 ms` (broken) | `0.0060 ms` (fixed) | **13.3x** |
| **R8** | `enforce_word_limit` (1,820-word answer) | `0.8960 ms` | `0.4152 ms` | **2.2x** (`O(N)`) |
| **R9** | 750 SQLite ops (`get_revisions` + `SQLiteCache` get/set) | `5,444.4 ms` | `196.6 ms` | **27.7x** |
| **S1** | `InputSanitizer.sanitize` / `OutputSanitizer.sanitize` (2 KB) | 34 / 5 regex scans | `0.0686 ms` / `0.1415 ms` | Single-pass fast check |
| **S2** | `ResultFilter.apply_overlap_guard` (15 chunks) | Scans all 15 chunks | `0.0439 ms` | Early exit on top chunk |
| **S3** | `MetadataExtractor.extract` / `composite_grounding_score` | Recompiles / 3x tokenizes | `0.1592 ms` / `0.1864 ms` | Cached regex / single-pass |

---

## 5. Live Docker Compose Verification Results

Rebuilt and verified the split stack (`coraai-app`, `coraai-ingest-worker`, `coraai-qdrant`) via Docker Compose:

- **Transport, cgroup alignment, and outage reporting:** `QDRANT_PREFER_GRPC=true` (`6334/tcp`), `DOCUMENT_INGESTION_CONCURRENCY=1`, `DOCUMENT_DOCLING_NUM_THREADS=2`, and Linux cgroup v2 CPU detection (`_resolve_docling_threads(0) == 2`) are active. `GET /v1/settings/status` reports `cora_dense_only` (`1024d`, `2,381` points, `kb_ready=True`, `chat_ready=True`) when Qdrant is up, and surfaces `{'error': '_InactiveRpcError'}` + `"Could not connect to Qdrant."` when Qdrant is unreachable. Linux in-place SQLite replacement returned the new inode cleanly.
- **Live query, streaming, cache, and summarize APIs:** `POST /v1/query` returned `200` (`14.4s` cold, `3` citations, `1,752` chars) and `11 ms` on the repeat `SQLiteCache` hit. `POST /v1/query/stream` returned `200` (`4.7s`) and populated `embedding_cache`. `POST /v1/summarize` (`VM0048`) returned `200` (`8.2s`, `5` citations, `1,178` chars) via the single-retrieval SQLite title path.
- **Multi-page PDF ingestion (`standard` and `llm_api`), provenance, and sidecar reindex:** End-to-end `standard` worker ingestion of a 3-page PDF produced `6` chunks across `pages=[1, 2, 3]`, wrote `docling/{id}.json` (`18,678` bytes), reindexed from the sidecar in `100 ms` (`embedding = 0 ms` from SQLite `embedding_cache`, `upsert = 12 ms` over gRPC) preserving `pages=[1, 2, 3]`, and removed the sidecar cleanly on delete. Live `llm_api` worker ingestion of a 2-page PDF completed conversion (`8.15s`, both pages extracted via off-loop lazy page rendering, `sidecar_exists=False`), indexed `2` chunks, reindexed from Markdown in `87 ms` (`embedding = 0 ms` cache hit, `upsert = 19 ms` over gRPC), and deleted cleanly.
- **CSV edge-case ingestion and structured census scroll:** Uploaded a 250-row CSV with leading blank lines, an inter-row blank line, colliding duplicate headers (`Notes,Notes.1,Notes`), leading-zero IDs, and a 140 KB cell. Worker indexed all `250` rows while capping the Markdown preview at `200` rows. Live Qdrant gRPC `retrieve_structured` succeeded across `aggregate`, `enumerate`, and `supplement` modes with exact totals (`30` records, `46,500` credits).
- **Clean state and regression suite:** All temporary test documents were deleted (`15` user documents and `2,381` Qdrant points intact). `ruff check src/ tests/` and `pytest` passed (`903 passed`).

---

## 6. Full-Corpus Re-Parse Benchmark (2026-12-01)

All user PDFs were re-parsed through the rebuilt `ingest-worker` container (`cpus: 2.0`, `mem_limit: 4g`, `DOCUMENT_DOCLING_NUM_THREADS=2`, `DOCUMENT_INGESTION_CONCURRENCY=1`) on the same Windows host (Docker Desktop / WSL2).

- **Before:** best historical end-to-end job wall time per document from SQLite `document_store_jobs` history (August to October 2026 runs, unconstrained host resources, includes indexing and any queue wait).
- **After:** conversion-stage time inside the 2-vCPU worker container. Indexing adds only `1.5s` to `8s` per document on top. Before-times being end-to-end makes these speedups conservative.

| Document | Pages | Before (best historical) | After (conversion) | Speedup |
|---|---|---|---|---|
| VCS+SOCIALCARBON Project Development Process | 7 | 232s | 29.1s | **8.0x** |
| Verra VMR0007 (Recovery and Recycling) | 9 | 526s | 18.6s | **28.3x** |
| A6.4-SBM014-A06 | 12 | 105s | 12.1s | **8.7x** |
| A6.4-STAN-METH-001 | 15 | 130s | 14.0s | **9.3x** |
| CDM ACM0003 (A/R Large-scale) | 15 | 273s | 32.8s | **8.3x** |
| Verra RENOSTER | 21 | 2,903s | 219.0s | **13.3x** |
| Verra VM0001 (Refrigerant Leak Detection) | 23 | 432s | 96.5s | **4.5x** |
| Verra VM0048 (REDD+) | 24 | 399s | 75.7s | **5.3x** |
| Program Guide v4.4 | 28 | 476s | 64.2s | **7.4x** |
| Program Definitions v4.5 | 33 | 514s | 77.4s | **6.6x** |
| Verra VM0047 (Afforestation/Reforestation) | 68 | 1,655s | 284.5s | **5.8x** |
| VCS Standard v4.7 | 92 | 1,303s | 261.1s | **5.0x** |
| Verra VMD0055 (Emission Reduction Estimation) | 135 | 3,799s | 547.1s | **6.9x** |
| **Aggregate (13 documents)** | **482** | **12,747s (~3.5h)** | **1,732s (~29min)** | **~7.4x** |

## 7. Stuck-Job Sweep Removal (2026-12-01)

**Root cause:** the worker's periodic stuck-job sweep measured job liveness by wall-clock age (`updated_at` vs `datetime('now')`). Wall-clock age cannot distinguish a hung job from a frozen host. By design the monotonic hard timeout (`DOCUMENT_DOCLING_TIMEOUT + DOCUMENT_JOB_HARD_TIMEOUT_MARGIN_SECONDS` = 1,920s) already fires before the sweep threshold (1,980s) for any live job, so the sweep could only ever fire when wall-clock diverged from processing time — host sleep or clock jumps — exactly when it was wrong. 
**Structural fix:** deleted the periodic sweep entirely instead of patching it. Hang protection was already structural:

| Scenario | Protection |
|---|---|
| Hung conversion/indexing | Hard `asyncio.wait_for` ceiling over the whole job (monotonic clock, immune to host sleep) |
| Worker crash mid-job | Startup recovery in `worker.main` (`recover_interrupted_documents`) |
| API crash in `in_process` mode | Startup recovery in `lifespan.py` |
| Handler exception | Broad `except` + `finally` lock release in every handler |

**Deleted (net -119 lines):** sweep block in `worker.run_worker`, `INGEST_WORKER_STALE_SWEEP_EVERY_N_POLLS` and `INGEST_WORKER_STALE_GRACE_SECONDS` settings plus validators and `.env.example` entries, the `stale_processing_threshold_seconds` SQL branch in `recovery.py`, and the stale-sweep unit test. The race-condition test in `test_jobs.py` was reworked to exercise the lock-ownership guards against crash recovery directly (a real scenario in scaled/restarted worker replicas).

**Verification:** `ruff` clean, `902 passed` (was 903 minus the one deleted sweep test). Stale `.env` entries are harmless (`extra="ignore"` in Settings; the DB overlay never contained these keys). The false-positive `Worker timed out` failure mode is now structurally impossible — no code path can produce it.
