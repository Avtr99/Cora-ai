"""Tests for the embeddings/reranker settings routes.

Covers the P0 fix: embeddings and reranker must NOT share API keys via a
single DB row. Before the fix, both routes wrote to ``voyage_api_key`` /
``cohere_api_key``, so the last writer won and the other subsystem silently
used the wrong key.
"""

import pytest
from fastapi.testclient import TestClient
from unittest.mock import patch, AsyncMock, MagicMock

from src.api.main import app


@pytest.fixture
def test_client():
    return TestClient(app)


class TestSharedApiKeyIsolation:
    """The shared-key cross-contamination bug: embeddings and reranker must
    keep independent API keys.

    Before the fix, both routes wrote to the same ``voyage_api_key`` /
    ``cohere_api_key`` DB key. Saving embeddings with key A then reranker
    with key B silently overwrote the embeddings key. These tests pin the
    fix: each subsystem reads its own scoped DB key.
    """

    def test_embeddings_voyage_key_does_not_overwrite_reranker_key(self, test_client):
        """Saving embeddings with key A and reranker with key B leaves each
        subsystem reading its own key.

        The test captures the DB writes from each PUT and asserts the key
        namespaces are disjoint — the embeddings write must not touch the
        reranker's key and vice versa.
        """
        saved_keys: dict = {}

        def fake_save(settings_dict):
            saved_keys.update(settings_dict)

        # GET returns a configured state so the PUT response model is happy.
        def fake_get_settings():
            s = MagicMock()
            s.EMBEDDING_PROVIDER = "voyage"
            s.EMBEDDING_MODEL = "voyage-4-lite"
            s.EMBEDDING_DIM = 1024
            s.OLLAMA_BASE_URL = "http://localhost:11434"
            s.RERANK_PROVIDER = "voyage"
            s.RERANK_MODEL = "rerank-2.5"
            # Each subsystem reads its OWN scoped key.
            s.EMBEDDING_VOYAGE_API_KEY = "emb-key-A"
            s.RERANKER_VOYAGE_API_KEY = "rerank-key-B"
            return s

        with patch("src.api.settings_routes.embeddings.save_app_settings", side_effect=fake_save), \
             patch("src.api.settings_routes.reranker.save_app_settings", side_effect=fake_save), \
             patch("src.api.settings_routes.embeddings.get_settings", side_effect=fake_get_settings), \
             patch("src.api.settings_routes.reranker.get_settings", side_effect=fake_get_settings), \
             patch("src.api.settings_routes.embeddings.reload_settings"), \
             patch("src.api.settings_routes.reranker.reload_settings"), \
             patch("src.api.settings_routes.embeddings.invalidate_query_cache_for_config_change", new=AsyncMock()), \
             patch("src.api.settings_routes.reranker.invalidate_query_cache_for_config_change", new=AsyncMock()), \
             patch("src.api.settings_routes.embeddings.embedding_has_api_key", return_value=True), \
             patch("src.api.settings_routes.reranker.reranker_has_api_key", return_value=True):
            # Save embeddings with key A
            r1 = test_client.put("/v1/settings/embeddings", json={
                "provider": "voyage", "api_key": "emb-key-A",
            })
            assert r1.status_code == 200, r1.text
            # Save reranker with key B
            r2 = test_client.put("/v1/settings/reranker", json={
                "provider": "voyage", "api_key": "rerank-key-B",
            })
            assert r2.status_code == 200, r2.text

        # The embeddings write must use the embedding-scoped key, NOT the
        # shared key the reranker also writes.
        assert saved_keys.get("embedding_voyage_api_key") == "emb-key-A", \
            "embeddings must write to embedding_voyage_api_key, not the shared voyage_api_key"
        assert saved_keys.get("reranker_voyage_api_key") == "rerank-key-B", \
            "reranker must write to reranker_voyage_api_key, not the shared voyage_api_key"
        # The shared key must NOT be written by either route.
        assert "voyage_api_key" not in saved_keys, \
            "neither route should write the shared voyage_api_key — that is the bug"

    def test_embeddings_cohere_key_does_not_overwrite_reranker_key(self, test_client):
        """Same isolation check for the Cohere provider."""
        saved_keys: dict = {}

        def fake_save(settings_dict):
            saved_keys.update(settings_dict)

        def fake_get_settings():
            s = MagicMock()
            s.EMBEDDING_PROVIDER = "cohere"
            s.EMBEDDING_MODEL = "embed-english-v3"
            s.EMBEDDING_DIM = 1024
            s.OLLAMA_BASE_URL = "http://localhost:11434"
            s.RERANK_PROVIDER = "cohere"
            s.RERANK_MODEL = "rerank-english-v3.0"
            s.EMBEDDING_COHERE_API_KEY = "emb-cohere-A"
            s.RERANKER_COHERE_API_KEY = "rerank-cohere-B"
            return s

        with patch("src.api.settings_routes.embeddings.save_app_settings", side_effect=fake_save), \
             patch("src.api.settings_routes.reranker.save_app_settings", side_effect=fake_save), \
             patch("src.api.settings_routes.embeddings.get_settings", side_effect=fake_get_settings), \
             patch("src.api.settings_routes.reranker.get_settings", side_effect=fake_get_settings), \
             patch("src.api.settings_routes.embeddings.reload_settings"), \
             patch("src.api.settings_routes.reranker.reload_settings"), \
             patch("src.api.settings_routes.embeddings.invalidate_query_cache_for_config_change", new=AsyncMock()), \
             patch("src.api.settings_routes.reranker.invalidate_query_cache_for_config_change", new=AsyncMock()), \
             patch("src.api.settings_routes.embeddings.embedding_has_api_key", return_value=True), \
             patch("src.api.settings_routes.reranker.reranker_has_api_key", return_value=True):
            test_client.put("/v1/settings/embeddings", json={
                "provider": "cohere", "api_key": "emb-cohere-A",
            })
            test_client.put("/v1/settings/reranker", json={
                "provider": "cohere", "api_key": "rerank-cohere-B",
            })

        assert saved_keys.get("embedding_cohere_api_key") == "emb-cohere-A"
        assert saved_keys.get("reranker_cohere_api_key") == "rerank-cohere-B"
        assert "cohere_api_key" not in saved_keys, \
            "neither route should write the shared cohere_api_key — that is the bug"

    def test_embeddings_openai_key_uses_scoped_key(self, test_client):
        """OpenAI key for embeddings must be scoped (embeddings-only)."""
        saved_keys: dict = {}

        def fake_save(settings_dict):
            saved_keys.update(settings_dict)

        def fake_get_settings():
            s = MagicMock()
            s.EMBEDDING_PROVIDER = "openai"
            s.EMBEDDING_MODEL = "text-embedding-3-small"
            s.EMBEDDING_DIM = 1024
            s.OLLAMA_BASE_URL = "http://localhost:11434"
            s.EMBEDDING_OPENAI_API_KEY = "emb-openai-A"
            return s

        with patch("src.api.settings_routes.embeddings.save_app_settings", side_effect=fake_save), \
             patch("src.api.settings_routes.embeddings.get_settings", side_effect=fake_get_settings), \
             patch("src.api.settings_routes.embeddings.reload_settings"), \
             patch("src.api.settings_routes.embeddings.invalidate_query_cache_for_config_change", new=AsyncMock()), \
             patch("src.api.settings_routes.embeddings.embedding_has_api_key", return_value=True):
            r = test_client.put("/v1/settings/embeddings", json={
                "provider": "openai", "api_key": "emb-openai-A",
            })
            assert r.status_code == 200, r.text

        assert saved_keys.get("embedding_openai_api_key") == "emb-openai-A"
        assert "openai_api_key" not in saved_keys, \
            "embeddings must not write the shared openai_api_key — that collides with the LLM subsystem"

    def test_embedding_has_api_key_reads_scoped_voyage_key(self):
        """The has_api_key helper reads the embedding-scoped key first, falling
        back to the shared .env key. This pins the read path of the fix:
        a scoped key alone is sufficient; the shared key is a fallback."""
        from src.api.settings_routes.helpers import embedding_has_api_key

        # Scoped key set, shared key unset -> configured
        s = MagicMock()
        s.EMBEDDING_PROVIDER = "voyage"
        s.EMBEDDING_VOYAGE_API_KEY = "emb-key"
        s.VOYAGE_API_KEY = None
        assert embedding_has_api_key(s) is True

        # Scoped key unset, shared key set -> still configured (env fallback)
        s.EMBEDDING_VOYAGE_API_KEY = None
        s.VOYAGE_API_KEY = "shared-key"
        assert embedding_has_api_key(s) is True, \
            "embedding_has_api_key must fall back to the shared VOYAGE_API_KEY for .env-only operators"

        # Both unset -> not configured
        s.EMBEDDING_VOYAGE_API_KEY = None
        s.VOYAGE_API_KEY = None
        assert embedding_has_api_key(s) is False

    def test_reranker_has_api_key_reads_scoped_voyage_key(self):
        """Same pin for the reranker read path: scoped key first, env fallback."""
        from src.api.settings_routes.helpers import reranker_has_api_key

        s = MagicMock()
        s.RERANK_PROVIDER = "voyage"
        s.RERANKER_VOYAGE_API_KEY = "rerank-key"
        s.VOYAGE_API_KEY = None
        assert reranker_has_api_key(s) is True

        s.RERANKER_VOYAGE_API_KEY = None
        s.VOYAGE_API_KEY = "shared-key"
        assert reranker_has_api_key(s) is True, \
            "reranker_has_api_key must fall back to the shared VOYAGE_API_KEY for .env-only operators"

        s.RERANKER_VOYAGE_API_KEY = None
        s.VOYAGE_API_KEY = None
        assert reranker_has_api_key(s) is False


class TestEmbeddingCacheAndDatabasePooling:
    """Verify durable SQLite float32 BLOB embedding_cache, asymmetric query/doc
    namespace isolation, single-retrieval summarize_document, and pooled SQLite
    transaction rollback/isolation."""

    def test_cached_embeddings_persists_docs_and_separates_query_namespace(
        self, tmp_path, monkeypatch
    ):
        from langchain_core.embeddings import Embeddings

        from src.config import reset_settings_singleton
        from src.db.database import close_thread_connection
        from src.embeddings.embedding_cache import CachedEmbeddings

        db_file = tmp_path / "emb_cache.db"
        monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file.as_posix()}")
        reset_settings_singleton()

        class _CountingEmbeddings(Embeddings):
            def __init__(self) -> None:
                self.doc_calls: list[list[str]] = []
                self.query_calls: list[str] = []

            def embed_documents(self, texts: list[str]) -> list[list[float]]:
                self.doc_calls.append(list(texts))
                return [[1.0, float(len(t))] for t in texts]

            def embed_query(self, text: str) -> list[float]:
                self.query_calls.append(text)
                return [-1.0, float(len(text))]

        try:
            inner1 = _CountingEmbeddings()
            cached1 = CachedEmbeddings(inner1, provider="voyage", model="voyage-4-lite", dim=2)
            v1 = cached1.embed_documents(["alpha", "beta"])
            assert len(inner1.doc_calls) == 1
            # Query namespace must not collide with document namespace for identical text.
            qv = cached1.embed_query("alpha")
            assert qv[0] == -1.0 and v1[0][0] == 1.0
            assert cached1.embed_query("alpha") == qv
            assert len(inner1.query_calls) == 1

            # New instance (simulating container restart / reindex) hits SQLite for "alpha"
            # and only embeds the new chunk "gamma".
            inner2 = _CountingEmbeddings()
            cached2 = CachedEmbeddings(inner2, provider="voyage", model="voyage-4-lite", dim=2)
            v2 = cached2.embed_documents(["alpha", "gamma"])
            assert inner2.doc_calls == [["gamma"]]
            assert v2[0] == pytest.approx(v1[0], rel=1e-6)

            # Different model tag never collides with cached vectors.
            inner3 = _CountingEmbeddings()
            cached3 = CachedEmbeddings(inner3, provider="openai", model="text-embedding-3-small", dim=2)
            cached3.embed_documents(["alpha"])
            assert inner3.doc_calls == [["alpha"]]
        finally:
            close_thread_connection()
            reset_settings_singleton()

    def test_pooled_sqlite_connection_rolls_back_and_isolates_nested_calls(
        self, tmp_path, monkeypatch
    ):
        from src.config import reset_settings_singleton
        from src.db.database import close_thread_connection, get_connection

        db_file = tmp_path / "pool.db"
        monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file.as_posix()}")
        reset_settings_singleton()

        try:
            c1 = get_connection()
            c1.execute("CREATE TABLE items (name TEXT)")
            c1.commit()
            c1.close()

            # Uncommitted write must roll back automatically on close().
            c2 = get_connection()
            assert c2 is c1
            c2.execute("INSERT INTO items (name) VALUES ('uncommitted')")
            # Nested get_connection() while c2 is leased must get a separate connection.
            nested = get_connection()
            assert nested is not c2
            nested.close()
            c2.close()

            c3 = get_connection()
            assert c3 is c1
            rows = c3.execute("SELECT name FROM items").fetchall()
            assert rows == []
            c3.close()
        finally:
            close_thread_connection()
            reset_settings_singleton()

    @pytest.mark.asyncio
    async def test_summarize_document_retrieves_once_when_title_in_db(
        self, tmp_path, monkeypatch
    ):
        from src.config import reset_settings_singleton
        from src.db.database import close_thread_connection, get_connection
        from src.query_processing.summarize_service import summarize_document

        db_file = tmp_path / "sum.db"
        monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file.as_posix()}")
        reset_settings_singleton()

        try:
            conn = get_connection()
            conn.execute(
                """
                CREATE TABLE document_store_documents (
                    id TEXT PRIMARY KEY,
                    document_id TEXT,
                    title TEXT,
                    status TEXT,
                    updated_at TEXT
                )
                """
            )
            conn.execute(
                "INSERT INTO document_store_documents VALUES ('doc_1', 'VM0048', 'VM0048: REDD+', 'indexed', '2026-01-01')"
            )
            conn.commit()
            conn.close()

            retriever = MagicMock()
            retriever.retrieve = AsyncMock(
                return_value={
                    "documents": ["VM0048 baseline rules excerpt."],
                    "metadatas": [{"title": "VM0048: REDD+", "document_id": "VM0048"}],
                    "distances": [0.1],
                }
            )
            llm = MagicMock()
            llm.generate_text = AsyncMock(return_value="Grounded VM0048 baseline rules summary.")

            res = await summarize_document(
                style="methodology_overview",
                document_id="VM0048",
                top_k=4,
                retriever=retriever,
                gemini_client=llm,
            )
            assert retriever.retrieve.await_count == 1
            assert "VM0048: REDD+" in retriever.retrieve.await_args.kwargs["query"]
            assert res["document_id"] == "VM0048"
        finally:
            close_thread_connection()
            reset_settings_singleton()

    def test_post_processing_boosts_legacy_chunk_missing_indexed_codes(self):
        """Even when an older Qdrant point has methodology_codes=None, querying a
        newly added registry code still boosts the chunk mentioning it."""
        from src.retrieval.result_processor import apply_post_processing

        results = {
            "ids": ["other", "legacy_match"],
            "documents": [
                "General forest carbon intro.",
                "Requirements under OxC-101 methodology for biodiversity.",
            ],
            "metadatas": [
                {"source": "intro.pdf", "methodology_codes": None},
                {"source": "legacy.pdf", "methodology_codes": None},
            ],
            "distances": [0.1, 0.2],
            "scores": [0.9, 0.8],
        }
        boosted = apply_post_processing(results, "What does OxC-101 require?", max_per_source=5)
        assert boosted["ids"][0] == "legacy_match"

    def test_create_qdrant_client_forwards_grpc_and_disables_version_probe(
        self, monkeypatch
    ):
        from src.config import reset_settings_singleton
        from src.retrieval.qdrant_client_factory import create_qdrant_client

        monkeypatch.setenv("QDRANT_URL", "http://qdrant:6333")
        monkeypatch.setenv("QDRANT_PREFER_GRPC", "true")
        monkeypatch.setenv("QDRANT_GRPC_PORT", "6334")
        reset_settings_singleton()
        try:
            with patch("qdrant_client.QdrantClient") as mock_cls:
                create_qdrant_client(timeout=15)
                mock_cls.assert_called_once_with(
                    url="http://qdrant:6333",
                    timeout=15,
                    prefer_grpc=True,
                    grpc_port=6334,
                    check_compatibility=False,
                )
        finally:
            reset_settings_singleton()

    def test_qdrant_grpc_errors_handled_in_fallback_and_filter_boundary(self):
        import grpc

        from src.retrieval.filter_builder import handle_filter_search_error
        from src.retrieval.result_processor import RETRIEVAL_FALLBACK_EXCEPTIONS

        class _FakeRpcError(grpc.RpcError):
            def __init__(self, status_code: grpc.StatusCode, details: str) -> None:
                super().__init__(details)
                self._code = status_code
                self._details = details

            def code(self) -> grpc.StatusCode:
                return self._code

            def details(self) -> str:
                return self._details

        missing_coll = _FakeRpcError(
            grpc.StatusCode.NOT_FOUND, "Collection `cora_dense_only` doesn't exist!"
        )
        assert isinstance(missing_coll, RETRIEVAL_FALLBACK_EXCEPTIONS)
        should_fb, _, code = handle_filter_search_error(missing_coll, allow_unfiltered_fallback=True)
        assert should_fb is False and code == 404

        missing_idx = _FakeRpcError(
            grpc.StatusCode.INVALID_ARGUMENT,
            'Index required but not found for "metadata.registry"',
        )
        should_fb2, msg2, code2 = handle_filter_search_error(
            missing_idx, allow_unfiltered_fallback=True
        )
        assert should_fb2 is True and code2 == 400 and "index required" in msg2.lower()

    def test_pooled_sqlite_mid_lease_eviction_closes_evicted_connection(
        self, tmp_path, monkeypatch
    ):
        import sqlite3

        from src.config import reset_settings_singleton
        from src.db.database import close_thread_connection, get_connection

        db_a = tmp_path / "a.db"
        db_b = tmp_path / "b.db"
        monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_a.as_posix()}")
        reset_settings_singleton()
        try:
            c_a = get_connection()
            c_a.execute("CREATE TABLE t (x INT)")
            # Switch DATABASE_URL while c_a is still leased.
            monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_b.as_posix()}")
            reset_settings_singleton()
            c_b = get_connection()
            assert c_b is not c_a
            c_b.close()

            # Closing evicted c_a must actually close the underlying sqlite3 handle.
            c_a.close()
            with pytest.raises(sqlite3.ProgrammingError):
                c_a.execute("SELECT 1")
        finally:
            close_thread_connection()
            reset_settings_singleton()

    def test_custom_multi_group_id_pattern_and_epoch_cache_invalidation(
        self, tmp_path, monkeypatch
    ):
        import json

        from src.config import reset_settings_singleton
        from src.registry_config.registry_patterns import (
            clear_registry_cache,
            find_document_codes,
            get_registry_cache_epoch,
        )
        from src.retrieval.structured_detection import detect_structured_list_query

        custom_file = tmp_path / "custom_patterns.json"
        custom_file.write_text(
            json.dumps(
                [
                    {
                        "name": "CustomReg",
                        "content_markers": ["customreg"],
                        "id_patterns": [r"\b(CUST-\d+)(\.\d+)?\b"],
                        "version_patterns": [],
                        "row_entity": "voucher",
                        "row_entity_plural": "vouchers",
                    }
                ]
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("CUSTOM_REGISTRY_PATTERNS", str(custom_file))
        reset_settings_singleton()
        epoch_before = get_registry_cache_epoch()
        clear_registry_cache()
        try:
            assert get_registry_cache_epoch() > epoch_before
            # Must extract the outermost group "CUST-100", not trailing ".2".
            assert find_document_codes("See CUST-100.2 for rules") == ["CUST-100"]
            spec = detect_structured_list_query("How many CustomReg vouchers are registered?")
            assert spec is not None and spec.mode == "aggregate"
        finally:
            monkeypatch.delenv("CUSTOM_REGISTRY_PATTERNS", raising=False)
            reset_settings_singleton()
            clear_registry_cache()

    @pytest.mark.asyncio
    async def test_config_status_surfaces_qdrant_grpc_unavailable_and_ignores_not_found(self):
        import grpc

        from src.api.settings_routes.status import get_config_status

        class _FakeRpcError(grpc.RpcError):
            def __init__(self, status_code: grpc.StatusCode, details: str) -> None:
                super().__init__(details)
                self._code = status_code
                self._details = details

            def code(self) -> grpc.StatusCode:
                return self._code

            def details(self) -> str:
                return self._details

        def _make_client(err: Exception):
            return type(
                "MockClient",
                (),
                {
                    "get_collection": lambda self, name: (_ for _ in ()).throw(err),
                    "close": lambda self: None,
                },
            )()

        with patch("src.api.settings_routes.status.get_llm_settings", return_value={
            "provider": "gemini",
            "api_key": "k",
            "model_main": "m",
            "model_lite": "l",
            "base_url": None,
            "organization": None,
        }), patch("src.api.settings_routes.status.is_llm_configured", return_value=True):
            # UNAVAILABLE must surface as a Qdrant connection error, not silent None.
            with patch(
                "qdrant_client.QdrantClient",
                return_value=_make_client(_FakeRpcError(grpc.StatusCode.UNAVAILABLE, "down")),
            ):
                resp_down = await get_config_status()
            assert resp_down.qdrant == {"error": "_FakeRpcError"}
            assert "Could not connect to Qdrant." in resp_down.warnings

            # NOT_FOUND across candidate collections means Qdrant is reachable with no collection yet.
            with patch(
                "qdrant_client.QdrantClient",
                return_value=_make_client(_FakeRpcError(grpc.StatusCode.NOT_FOUND, "missing")),
            ):
                resp_empty = await get_config_status()
            assert resp_empty.qdrant is None
            assert "Could not connect to Qdrant." not in resp_empty.warnings

    def test_pooled_sqlite_handles_configure_failure_and_file_identity_swap(
        self, tmp_path, monkeypatch
    ):
        import sqlite3

        from src.config import reset_settings_singleton
        from src.db import database

        db_file = tmp_path / "ident.db"
        monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file.as_posix()}")
        reset_settings_singleton()
        try:
            c1 = database.get_connection()
            c1.close()

            # Simulate an in-place DB file replacement (different inode / dev).
            orig_ident = database._file_identity
            monkeypatch.setattr(database, "_file_identity", lambda p: (999, 999))
            c2 = database.get_connection()
            assert c2 is not c1
            with pytest.raises(sqlite3.ProgrammingError):
                c1.execute("SELECT 1")
            c2.close()
            monkeypatch.setattr(database, "_file_identity", orig_ident)

            # Failure during _configure_connection must close the new handle instead of leaking it.
            opened: list[sqlite3.Connection] = []
            orig_cfg = database._configure_connection

            def _failing_cfg(conn, mode):
                opened.append(conn)
                raise sqlite3.OperationalError("simulated lock")

            database.close_thread_connection()
            monkeypatch.setattr(database, "_configure_connection", _failing_cfg)
            with pytest.raises(sqlite3.OperationalError, match="simulated lock"):
                database.get_connection()
            assert len(opened) == 1
            with pytest.raises(sqlite3.ProgrammingError):
                opened[0].execute("SELECT 1")
            monkeypatch.setattr(database, "_configure_connection", orig_cfg)
        finally:
            database.close_thread_connection()
            reset_settings_singleton()

    def test_query_code_matcher_handles_empty_codes_and_string_methodology_codes(self):
        from src.retrieval.result_processor import (
            _build_query_code_matcher,
            _chunk_matches_query_codes,
        )

        assert _build_query_code_matcher({"---", ""}) is None
        assert (
            _chunk_matches_query_codes(
                "general text",
                "doc.pdf",
                {"methodology_codes": "VM0048"},
                {"V"},
                None,
            )
            is False
        )

