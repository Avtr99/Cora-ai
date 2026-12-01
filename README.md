# Cora AI

[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](./LICENSE)
[![CI](https://github.com/Avtr99/Cora-ai/actions/workflows/ci.yml/badge.svg)](https://github.com/Avtr99/Cora-ai/actions/workflows/ci.yml)
[![OpenSSF Best Practices](https://www.bestpractices.dev/projects/13501/badge)](https://www.bestpractices.dev/projects/13501)
[![Python](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/)
[![Docker](https://img.shields.io/badge/Docker-2496ED?logo=docker&logoColor=white)](https://www.docker.com/)
[![Keep a Changelog](https://img.shields.io/badge/keep%20a%20changelog-1.1.0-ffdd67)](https://keepachangelog.com/en/1.1.0/)
[![Semantic Versioning](https://img.shields.io/badge/semver-2.0.0-blue)](https://semver.org/spec/v2.0.0.html)
[![SDG 13](https://img.shields.io/badge/SDG%2013-Climate%20Action-3F7E44)](https://sdgs.un.org/goals/goal13)
[![SDG 4](https://img.shields.io/badge/SDG%204-Quality%20Education-C5192D)](https://sdgs.un.org/goals/goal4)

<p align="center">
  <img src="frontend/public/cora_socials.png" alt="Cora AI — explore the Voluntary Carbon Market" width="100%">
</p>

**An educational AI assistant for the Voluntary Carbon Market (VCM).**

Cora explains methodologies, pricing, and policies in plain language. It turns
dense registry documents, standards, and project details into answers that cite
their sources. The goal is to close the information gap in the voluntary
carbon markets.

Cora answers questions from your own documents. All persistent state stays
local in SQLite and Qdrant. Every external service (LLM, embeddings, reranker,
web search) is pluggable. There is no vendor lock-in.

Cora is an open-source **Digital Public Good**. It can run fully offline. You
can adapt it to any document domain, not only the VCM.

---

## For AI coding agents

If you are an AI agent (Claude Code, Cursor, Devin) that works in this repo, start here:

> Read this README and `.env.example` for the full configuration. To set up: copy
> `.env.example` to `.env` and add your keys. Start the stack with
> `docker compose up -d --build`. This starts `app`, `ingest-worker`, and Qdrant.
> To run without Docker: start Qdrant on `localhost:6333`, build the frontend
> with `cd frontend && npm run build`, then run `python -m src.api.main`.
> Run tests with `pytest`. Lint with `ruff check src/`. Access settings through
> the `get_settings()` singleton. Never read env vars directly. Set the LLM
> provider in the `/setup` UI or with `GEMINI_API_KEY`, `OPENAI_API_KEY`, or
> `OPENROUTER_API_KEY`. All providers are pluggable. Do not add hard cloud
> dependencies.

---

## Why it matters

The Voluntary Carbon Market is opaque. Methodologies, standards, and project
documents are spread across registries such as Verra, Gold Standard, ACR, CAR,
and Plan Vivo. Each registry has its own naming, versions, and acronyms.
Analysts, registry staff, project developers, researchers, and learners spend
hours in PDFs to verify one claim or to understand one methodology.

Cora makes this knowledge searchable and verifiable. Add your documents. Build
the knowledge base once. Get answers with citations back to the source.

### Sustainable Development Goals alignment

Cora supports two UN Sustainable Development Goals:

- **SDG 13 — Climate Action.** The VCM sends private finance to emission-reduction
  and removal projects. Cora makes carbon-market rules easier to navigate. This
  lowers the barrier to credible climate finance.
- **SDG 4 — Quality Education.** Anyone can use Cora, from first-time learners
  to experienced practitioners. Users can question primary documents in plain
  language and trace each answer to its source.

### Digital Public Goods principles

- **Open source** under the Apache 2.0 License.
- **Local-first and data-sovereign.** No document content leaves your machine
  unless you select a cloud LLM. SQLite and Qdrant are the only persistent
  stores.
- **Pluggable by design.** You can swap the LLM, embeddings, reranker, and web
  search through env vars or the setup wizard. A fully local, zero-cost
  configuration is possible.
- **Adaptable beyond the VCM.** Collection descriptions, registry patterns, and
  system instructions are configurable.

---

## Pluggable architecture

Every external service sits behind a provider interface. Pick the combination
that fits your budget, latency, and data rules. You can go from all-cloud to
fully offline.

| Layer | Default | Alternatives | Config |
|---|---|---|---|
| **LLM** (answers, routing, rewriting) | Google Gemini (`gemini-3.8-flash`) | OpenAI `gpt-6-luna`, OpenRouter (any model), Ollama / vLLM / LM Studio (local). Override the Gemini models with `GEMINI_MODEL_MAIN` / `GEMINI_MODEL_LITE`. Set the base URL and model in the `/setup` UI. | `GEMINI_API_KEY`, `OPENAI_API_KEY`, `OPENROUTER_API_KEY` |
| **Embeddings** | Voyage AI (`voyage-4-lite`, 1024d) | Cohere `embed-v4.0`, OpenAI `text-embedding-3-small`, Ollama (`bge-large-en-v1.5`, `nomic-embed-text`, …). The Voyage 4 series (`voyage-4-large`, `voyage-4`, `voyage-4-lite`, `voyage-4-nano`) shares one embedding space. You can mix models without re-indexing. | `EMBEDDING_PROVIDER`, `EMBEDDING_MODEL`, `EMBEDDING_DIM` |
| **Reranker** | Voyage AI (`rerank-2.5`) | Cohere rerank models, `none` (skip, fully offline) | `RERANK_PROVIDER`, `RERANK_MODEL` |
| **Web search** | Tavily | Disable with `ENABLE_WEB_SEARCH=false` | `SEARCH_PROVIDER`, `ENABLE_WEB_SEARCH` |
| **Vector store** | Qdrant (local Docker) | Any Qdrant instance (local or remote) | `QDRANT_URL`, `QDRANT_COLLECTION_NAME` |
| **PDF conversion** | Docling classical pipeline (local, CPU) | `llm_api` AI service (Gemini / gpt-6-luna / local vLLM). Set per document with `conversion_mode: standard / llm_api`. | `DOCUMENT_DOCLING_*`, `DOCUMENT_LLM_*` |

### Example configurations

**Gemini + Voyage + Tavily:**
```env
GEMINI_API_KEY=...
VOYAGE_API_KEY=...
TAVILY_API_KEY=...
```

**OpenAI gpt-6-luna:**
```env
OPENAI_API_KEY=...
VOYAGE_API_KEY=...
TAVILY_API_KEY=...
```
When `OPENAI_API_KEY` is set, the backend uses the official OpenAI endpoint and
the `gpt-6-luna` model. You can change the endpoint and the model in
**Settings → AI Model**.

**OpenRouter (one key, many models):**
```env
OPENROUTER_API_KEY=...
VOYAGE_API_KEY=...
TAVILY_API_KEY=...
```
Cora detects OpenRouter and uses `openai/gpt-6-luna` by default. You can select
any OpenRouter model in **Settings → AI Model**. The catalog is at
https://openrouter.ai/models. The model slug is the provider-prefixed ID, for
example `openai/gpt-6-luna`. Model availability changes often. Pick a current
slug from the catalog.

**Fully offline (no API keys, no data leaves the machine):**
```env
EMBEDDING_PROVIDER=ollama
OLLAMA_BASE_URL=http://localhost:11434
EMBEDDING_MODEL=bge-large-en-v1.5
EMBEDDING_DIM=1024
RERANK_PROVIDER=none
SEARCH_PROVIDER=none
ENABLE_WEB_SEARCH=false
```
Configure the Ollama LLM in **Settings → AI Model**. No API key is needed.

> **Note:** A change to `EMBEDDING_PROVIDER` or `EMBEDDING_DIM` requires a full
> re-ingestion of all documents. The Qdrant collection vector size is fixed at
> creation.

The setup wizard (`/setup`) selects the LLM provider at runtime. It writes to
SQLite and takes precedence over `.env`. When two providers are configured (for
example `GEMINI_API_KEY` + `OPENAI_API_KEY`), Cora falls back to the second
provider on 429 or quota errors.

### Recommended setup

For most users, start with the default stack. Adjust only when you hit a limit
or when you need offline operation.

| Use case | Recommended | Why |
|---|---|---|
| **General Q&A on text-based VCM PDFs** (methodologies, standards, project docs) | Gemini `gemini-3.8-flash` + Voyage `voyage-4-lite` embeddings + Voyage `rerank-2.5` + `standard` Docling ingestion | Gemini is the tested default: good quality at low cost with reliable rate limits. Voyage gives strong retrieval at low cost. Docling handles text and tables locally and free. |
| **Complex layouts** (scanned pages, dense charts, formulas, image-heavy reports) | Same as above, but ingest with `llm_api` mode (Gemini or gpt-6-luna) | The AI conversion service recovers structure that classical OCR misses, at about $0.002 per page. A paid API key is recommended. |
| **Strict data sovereignty / no external calls** | Ollama LLM + Ollama `bge-large-en-v1.5` embeddings + `RERANK_PROVIDER=none` + `SEARCH_PROVIDER=none` + `standard` Docling ingestion | Nothing leaves the machine. The host needs enough RAM for the selected model. |
| **Multi-model routing / cost optimization** | OpenRouter as the LLM provider | One API key, one endpoint, hundreds of models. Switch models in the AI Model settings. |

**Gemini free-tier note:** Google AI Studio has a free tier for Gemini models.
Its rate limits are too low for RAG workloads. Document ingestion and repeated
queries hit the limit fast. Use the free tier for a first test only. For real
use, upgrade to a paid AI Studio tier, switch to OpenRouter, or use a local
Ollama LLM.

### Where to get API keys

| Provider | What it powers | Get a key |
|---|---|---|
| Google Gemini | LLM (default) — free tier available | https://aistudio.google.com/apikey |
| Voyage AI | Embeddings + reranker (default) | https://dash.voyageai.com |
| Cohere | Embeddings + reranker (alternative) | https://dashboard.cohere.com |
| OpenAI | LLM + embeddings (alternative) | https://platform.openai.com/api-keys |
| OpenRouter | LLM (multi-provider, one key) | https://openrouter.ai/keys |
| Tavily | Web search (default) | https://app.tavily.com |
| Ollama | Local LLM + embeddings (offline) | https://ollama.com/download (no key needed) |

---

## What it does

- **Grounded Q&A.** Ask natural-language questions. Get answers with citations
  back to the source documents.
- **Multi-route RAG.** The orchestrator picks the best path for each query:
  knowledge base, web search, hybrid, or conversational.
- **Document ingestion.** Upload PDFs, Markdown, TXT, CSV, or JSON through the
  UI or the API. Two conversion modes exist: `standard` (local Docling pipeline,
  free, CPU) and `llm_api` (AI service, higher accuracy on complex layouts).
- **Streaming and async answers.** Token streaming over SSE, or queued async
  jobs for long queries.
- **Citations and provenance.** Each knowledge-base answer links back to the
  source chunk. An HTML sanitizer (`nh3`) keeps the rendered citations safe.
- **Transparent reasoning chain.** Each response carries `reasoning_steps`,
  `route`, `route_confidence`, `confidence`, and `sources`. Users can see how
  the answer was produced and which data source was used.
- **Relevance defense chain.** A four-layer filter (rerank floor, pre-generation
  gate, prompt instruction, post-generation check) blocks confident but wrong
  answers.

---

## Quick start (Docker Compose)

This is the fastest way to run Cora locally.

> **Note:** The Docker image is built for `linux/amd64`. The Python lockfiles
> are hashed for the x86_64 platform. On Apple Silicon or other arm64 hosts,
> Docker runs the image under emulation unless you build for `linux/amd64`.

### 1. Clone and configure

```bash
git clone <repo-url>
cd cora-ai
cp .env.example .env
```

Edit `.env` and set at least:

```env
GEMINI_API_KEY=your_gemini_api_key
VOYAGE_API_KEY=your_voyage_api_key      # default embedding + rerank provider
TAVILY_API_KEY=your_tavily_api_key      # default web search provider
```

### 2. Start the stack

```bash
docker compose up -d --build
```

This starts three services:

- `app` (FastAPI + built React SPA) on http://localhost:8000. The port binds to
  localhost. Only this machine can reach the app.
- `ingest-worker` (Docling PDF parser + Qdrant indexer). No exposed port. It
  polls SQLite for jobs.
- `qdrant` (vector database). No host port is published. `app` and
  `ingest-worker` reach it at `http://qdrant:6333` on the Compose network.

> **Network binding:** the app port binds to localhost, and `qdrant` does not
> publish a host port. To reach Cora from other machines on your network, set
> `CORA_BIND_ADDRESS=0.0.0.0` in `.env`. Also set `API_ACCESS_KEY` and
> `ENABLE_API_KEY_PROTECTION=true`, and serve the app over HTTPS through a
> reverse proxy. To reach Qdrant from the host, run
> `docker compose exec app curl http://qdrant:6333/collections`, or add a
> `docker-compose.override.yml` that maps `"127.0.0.1:6333:6333"`. See
> [Self-hosting Cora](docs/SELF_HOSTING.md) for remote access, reverse proxy,
> and backups.

The `app` and `ingest-worker` services share a `./data:/app/data` bind mount
for uploaded documents. A named volume (`cora_db_data`) holds the SQLite
database. The database must be on the named volume. Windows Docker Desktop and
WSL2 bind mounts do not support the POSIX locking that SQLite needs for
concurrent access from two containers. `docker-compose.yml` sets
`SQLITE_JOURNAL_MODE=WAL` for both containers.

> **Security note:** `docker-compose.yml` loads `.env` into the container
> environment. Anyone with access to the Docker daemon can read these values
> with `docker inspect`. For sensitive deployments, use
> [Docker secrets](https://docs.docker.com/engine/swarm/secrets/) or an external
> secret manager.

### 3. Verify

```bash
curl http://127.0.0.1:8000/live     # liveness: the process serves HTTP
curl http://127.0.0.1:8000/ready    # 200 when Cora can answer queries, 503 before that
curl http://127.0.0.1:8000/health   # summary dependency status (cached 15s)
```

### 4. Open the UI

Go to http://localhost:8000. On the first run, the onboarding wizard guides you
through LLM configuration if `.env` is not complete.

### 5. Ingest documents

Upload PDFs on the **Document Store** page, or use the API:

```bash
curl -X POST http://127.0.0.1:8000/v1/documents \
  -F "file=@/path/to/vcm-methodology.pdf" \
  -F "conversion_mode=standard"
```

### 6. Ask questions

```bash
curl -X POST http://127.0.0.1:8000/v1/query \
  -H "Content-Type: application/json" \
  -d '{"text": "What is the VCM?"}'
```

To continue a chat, send the `conversation_id` from the response. The server
reads the chat history. `message_id` is an optional client ID for the user
message. The request body has no `history` field.

```bash
curl -X POST http://127.0.0.1:8000/v1/query \
  -H "Content-Type: application/json" \
  -d '{"text": "Who publishes it?", "conversation_id": "<from the first response>", "message_id": "<a new UUID>"}'
```

---

## Manual development setup

Use this when you want to run the backend and the frontend separately.

### Backend

Requirements: Python 3.11.5+, a running Qdrant instance.

```bash
pip install -r requirements.txt           # runtime + ingestion
# or
pip install -r requirements.txt -r requirements-dev.txt  # + tests + RAGAS eval

# Start Qdrant
docker run -d -p 6333:6333 qdrant/qdrant:v1.18.2

# Copy and edit .env
cp .env.example .env
# Set QDRANT_URL=http://localhost:6333 and add your API keys
# Leave SQLITE_JOURNAL_MODE unset to use the default WAL on a real local filesystem

# Build the frontend so FastAPI can serve it
# (or use `npm run dev` in the frontend/ dir for Vite dev server on :8080)
cd frontend && npm ci && npm run build && cd ..

python -m src.api.main
```

The backend binds to `127.0.0.1` on http://localhost:8000. To expose it to
other machines, set `UVICORN_HOST=0.0.0.0` in `.env`. Exposing the app also
requires `ENABLE_API_KEY_PROTECTION=true`, an `API_ACCESS_KEY`, and HTTPS
through a reverse proxy. See [Self-hosting Cora](docs/SELF_HOSTING.md).

### Frontend

Requirements: Node.js 22+.

```bash
cd frontend
npm install
npm run dev
```

The Vite dev server runs on http://localhost:8080. CORS is configured for local
development. To build for production, run `npm run build`. FastAPI then serves
`frontend/dist/` as static files.

---

## Architecture

```
User Query
  ↓
QueryRewriter   (expand VCM acronyms, fix typos, resolve coreferences)
  ↓
Router          (regex → year check → keyword count → optional LLM fallback)
  ↓
RouteProcessor  (KB | Web | Hybrid | Conversational)
  ↓
Answer          (configured LLM: Gemini / OpenAI / Ollama / OpenRouter)
  ↓
CitationManager + optional Validator (post-generation relevance check)
```

**Backend:** FastAPI (`src/api`), agents (`src/agents`), retrieval (`src/retrieval`),
LLM clients (`src/query_processing`), embeddings factory (`src/embeddings`),
SQLite cache (`src/db`), citations (`src/citations`).

**Frontend:** Vite + React 18 + TypeScript + TanStack Query + Zustand + Tailwind CSS.

**Stores:** SQLite for cache, feedback, embeddings, and app settings
(`data/cora.db` in local dev, `/app/db/cora.db` in Docker). Qdrant stores vectors.

### Route decision flow

- **knowledge_base** — a four-layer defense chain, cheapest first:
  1. *Retrieval:* dense search → rerank → score floor → optional lexical-overlap
     guard → diversification + methodology boosting.
  2. *Pre-generation gate:* when the best doc scores below
     `KB_MIN_TOP_RELEVANCE_SCORE`, skip the knowledge base and fall back to web.
     This happens before any token is generated.
  3. *Answer generation:* the prompt tells the model to say "Information not
     found…" when the retrieved chunks do not answer the question.
  4. *Post-generation check:* `validator.check_relevance(query, answer)` runs on
     every sync request. Semantic similarity is not the same as answer relevance.
- **web_search** — a pluggable search provider fetches results. The LLM writes
  the answer with citation validation.
- **hybrid** — knowledge-base + web retrieval, then answer synthesis, then the
  post-generation check. When web search is not available, Cora returns a
  graceful "couldn't verify" reply.
- **conversational** — a short-circuit for greetings and chitchat. It bypasses
  the RAG pipeline and saves 2–4 LLM calls.

### Reliability

- Global orchestrator timeout: `RAG_TIMEOUT_MS` (45s).
- Circuit breakers on all external API calls, with `tenacity` exponential
  backoff. 5xx responses are retried. 429 responses fail fast.
- A single-tier SQLite query cache (24h TTL) persists across restarts. A durable
  embedding cache does the same. Agent-level in-memory caches deduplicate
  rapid routing and rewrite calls.

---

## Ingestion modes

### `standard` (default)

- Local, free, CPU-based. No data leaves the machine.
- Docling classical pipeline: layout model + RapidOCR (English) + TableFormer
  (fast mode).
- About 1–2 seconds per page on properly provisioned hardware. It keeps
  headings, tables, and reading order. It OCRs scanned pages. No VLM is loaded.
- Docker images prebake about 700MB of Docling models at build time. For
  non-Docker setups, prefetch with
  `python scripts/docker/download_docling_models.py ~/.cache/docling/models`
  (or set `DOCLING_ARTIFACTS_PATH`).

### `llm_api`

- An AI service, auto-detected: Gemini or gpt-6-luna through the
  OpenAI-compatible endpoint. Higher accuracy on complex layouts, charts,
  images, and formulas.
- Requires a paid API key or a self-hosted endpoint. Paid usage costs about
  $0.002 per page, with tunable concurrency and retries. Self-hosted usage is
  free after the endpoint is provisioned.
- Power users can point it at a local vLLM server (for example PaddleOCR-VL-1.6)
  with `OPENAI_BASE_URL`. This is a config change, not a code mode.

> **Large batches slow?** PDF conversion is CPU- and memory-bound. If the host
> has more resources, raise `DOCUMENT_INGESTION_CONCURRENCY`. See
> [the ingestion section](docs/ARCHITECTURE.md#9-ingestion-via-running-server).

---

## API highlights

| Method | Path | Purpose |
|---|---|---|
| GET | `/live` | Liveness. Returns 200 while the process serves HTTP. |
| GET | `/ready` | Readiness. Returns 200 when Cora can answer queries, else 503. A fresh install reports `setup_required` until you configure an LLM. |
| GET | `/health` | Summary dependency status (`status`, `version`, `timestamp`). Cached for 15 seconds. |
| GET | `/v1/health` | Full component detail. Needs the API key when `ENABLE_API_KEY_PROTECTION=true`. |
| POST | `/v1/query` | Synchronous RAG query |
| POST | `/v1/query/stream` | Streaming SSE query |
| POST | `/v1/query/async` | Async queued query (returns `job_id`) |
| GET | `/v1/query/async/{job_id}` | Poll async job |
| GET | `/v1/chats` | List your chats, most recently updated first |
| GET | `/v1/chats/{id}` | Get one chat with all its turns |
| DELETE | `/v1/chats/{id}` | Delete a chat and its turns |
| POST | `/v1/summarize` | Document summarization |
| POST | `/v1/documents` | Upload document |
| GET | `/v1/documents` | List documents |
| GET/POST | `/api/v1/settings/*` | LLM / app settings + setup wizard |
| GET | `/api/auth/session` | Login status for the SPA (`required`, `authenticated`, `owner_claim_required`, `user`) |
| POST | `/api/auth/session` | Log in with `{username, password}`. Sets the `cora_session` cookie |
| DELETE | `/api/auth/session` | Log out. Ends the session on the server and clears the `cora_session` cookie |
| POST | `/api/auth/owner` | One-time owner setup with the access key (`{api_key, username, password}`) |
| PUT | `/v1/account/password` | Change the owner password (`{current_password, new_password}`) |
| GET | `/docs` | OpenAPI Swagger UI |

Full interactive docs are available at `/docs` once the server runs.

---

## Configuration

All runtime settings live in `src/config.py` and load from `.env`. See
`.env.example` for every option. The most important ones:

| Variable | Why you need it |
|---|---|
| `GEMINI_API_KEY` | Use Google Gemini (default). Set the models with `GEMINI_MODEL_MAIN` / `GEMINI_MODEL_LITE`. |
| `OPENAI_API_KEY` | Use the OpenAI API. Defaults to `gpt-6-luna`. Override the model and base URL in the AI Model settings. |
| `OPENROUTER_API_KEY` | Use OpenRouter. Defaults to `openai/gpt-6-luna`. Switch models in the AI Model settings. |
| `EMBEDDING_PROVIDER` | `voyage` (default), `cohere`, `openai`, or `ollama` (local). |
| `RERANK_PROVIDER` | `voyage` (default), `cohere`, or `none`. |
| `SEARCH_PROVIDER` | `tavily` (default) or `none`. `none` disables web search entirely. `ENABLE_WEB_SEARCH=false` does the same. |
| `DATABASE_URL` | SQLite database path. `sqlite:///data/cora.db` for local dev, `sqlite:////app/db/cora.db` in Docker (named volume). |
| `SQLITE_JOURNAL_MODE` | `WAL` (default) for local dev and Docker. The Docker named volume supports the shared-memory requirement of WAL. |
| `QDRANT_COLLECTION_NAME` | Name of the Qdrant collection. Default is `cora_dense_only`. |

### KB relevance thresholds (tunable, with per-collection overrides)

| Setting | Default | Purpose |
|---|---|---|
| `RERANK_SCORE_THRESHOLD` | 0.2 | Hard rerank floor in the retriever. |
| `KB_MIN_TOP_RELEVANCE_SCORE` | 0.4 | Pre-generation gate. Below this, Cora falls back to web. |
| `QUERY_DOC_OVERLAP_THRESHOLD` | 0.0 (off) | Zero-cost lexical overlap guard. |
| `COLLECTION_RELEVANCE_OVERRIDES` | — | JSON map of per-collection threshold overrides. |
| `COLLECTION_NAME` | — | Human-readable name for a custom collection. Used in scope-limit replies ("I can only help with questions about X."). |

---

## Contributing

Contributions are welcome: bug reports, fixes, new pluggable providers,
documentation, and domain adaptations beyond the VCM. See
[CONTRIBUTING.md](CONTRIBUTING.md) for the full workflow.

Architecture rules to know up front:

- **Do not add hard cloud dependencies.** A new external service must sit
  behind a pluggable provider interface with at least one open-source or local
  alternative.
- **API endpoints** go under `/v1/`.
- **Database migrations** are `.sql` files in `migrations/`.
- Run `ruff check src/` (Python) and `npm run lint` (frontend) before a PR.
- Pre-commit hooks (`gitleaks` + `ruff`) must pass. Install them with
  `pre-commit install`.

Fork → branch → PR. Thank you for contributing.

---

## License

Apache License 2.0. See `LICENSE` and `NOTICE`.
