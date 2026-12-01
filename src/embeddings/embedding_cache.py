"""Durable SQLite + bounded in-memory LRU cache wrapper for LangChain Embeddings.

Wires the ``embedding_cache`` table from ``migrations/001_initial.sql`` so:
1. Document re-indexing reuses unchanged chunk vectors without external API calls.
2. Repeated query-embedding calls within a turn or session (e.g. filter
   relaxation retries, multi-round expansion) hit an in-memory LRU in <1 us.
3. Asymmetric providers (Voyage, Cohere) keep separate ``doc`` vs ``query``
   namespaces and include ``provider:model:dim`` in the hash key so switching
   models never returns incompatible vectors.
4. Vectors are stored as compact little-endian ``float32`` BLOBs (4 KB per
   1024d vector) while remaining backwards-compatible with JSON text rows.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sys
import threading
from array import array
from collections import OrderedDict
from typing import Any, List

from langchain_core.embeddings import Embeddings

from ..db.database import get_connection

logger = logging.getLogger(__name__)

_QUERY_LRU_MAXSIZE = 512
_SQLITE_IN_BATCH = 500


def _encode_vector(vec: List[float]) -> bytes:
    arr = array("f", vec)
    if sys.byteorder != "little":
        arr.byteswap()
    return arr.tobytes()


def _decode_vector(raw: Any) -> List[float]:
    if isinstance(raw, (bytes, bytearray, memoryview)):
        arr = array("f")
        arr.frombytes(bytes(raw))
        if sys.byteorder != "little":
            arr.byteswap()
        return arr.tolist()
    if isinstance(raw, str):
        return [float(x) for x in json.loads(raw)]
    return list(raw)


def _ensure_table_on_conn(conn: Any) -> None:
    if getattr(conn, "_embedding_cache_ready", False):
        return
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS embedding_cache (
            text_hash TEXT PRIMARY KEY,
            embedding BLOB NOT NULL,
            model TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    conn.commit()
    try:
        conn._embedding_cache_ready = True
    except AttributeError:
        pass


class CachedEmbeddings(Embeddings):
    """Transparent caching decorator around any LangChain ``Embeddings`` client."""

    def __init__(self, inner: Embeddings, *, provider: str, model: str, dim: int) -> None:
        self._inner = inner
        self._provider = provider
        self._model = model
        self._dim = dim
        self._model_tag = f"{provider}:{model}:{dim}"
        self._query_lru: OrderedDict[str, List[float]] = OrderedDict()
        self._lru_lock = threading.Lock()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def _hash_key(self, text: str, kind: str) -> str:
        payload = f"{self._model_tag}:{kind}\0{text}".encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    def _read_sqlite_batch(self, hashes: List[str]) -> dict[str, List[float]]:
        if not hashes:
            return {}
        found: dict[str, List[float]] = {}
        try:
            conn = get_connection()
            try:
                _ensure_table_on_conn(conn)
                cursor = conn.cursor()
                for i in range(0, len(hashes), _SQLITE_IN_BATCH):
                    chunk = hashes[i : i + _SQLITE_IN_BATCH]
                    placeholders = ",".join("?" for _ in chunk)
                    cursor.execute(
                        f"SELECT text_hash, embedding FROM embedding_cache WHERE text_hash IN ({placeholders})",
                        chunk,
                    )
                    for row in cursor.fetchall():
                        found[row["text_hash"]] = _decode_vector(row["embedding"])
            finally:
                conn.close()
        except Exception as exc:
            logger.debug("embedding_cache batch read skipped: %s", exc)
        return found

    def _write_sqlite_batch(self, items: List[tuple[str, List[float]]]) -> None:
        if not items:
            return
        try:
            conn = get_connection()
            try:
                _ensure_table_on_conn(conn)
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO embedding_cache (text_hash, embedding, model)
                    VALUES (?, ?, ?)
                    """,
                    [(h, _encode_vector(vec), self._model_tag) for h, vec in items],
                )
                conn.commit()
            finally:
                conn.close()
        except Exception as exc:
            logger.debug("embedding_cache batch write skipped: %s", exc)

    def embed_documents(self, texts: List[str]) -> List[List[float]]:
        if not texts:
            return []
        hashes = [self._hash_key(t, "doc") for t in texts]
        unique_hashes = list(dict.fromkeys(hashes))
        cached = self._read_sqlite_batch(unique_hashes)

        missing_texts: List[str] = []
        missing_hashes: List[str] = []
        seen_missing: set[str] = set()
        for text, h in zip(texts, hashes):
            if h not in cached and h not in seen_missing:
                seen_missing.add(h)
                missing_texts.append(text)
                missing_hashes.append(h)

        if missing_texts:
            computed = self._inner.embed_documents(missing_texts)
            new_items: List[tuple[str, List[float]]] = []
            for h, vec in zip(missing_hashes, computed, strict=True):
                cached[h] = vec
                new_items.append((h, vec))
            self._write_sqlite_batch(new_items)

        return [list(cached[h]) for h in hashes]

    def embed_query(self, text: str) -> List[float]:
        h = self._hash_key(text, "query")
        with self._lru_lock:
            hit = self._query_lru.get(h)
            if hit is not None:
                self._query_lru.move_to_end(h)
                return list(hit)

        db_hits = self._read_sqlite_batch([h])
        if h in db_hits:
            vec = db_hits[h]
        else:
            vec = self._inner.embed_query(text)
            self._write_sqlite_batch([(h, vec)])

        with self._lru_lock:
            self._query_lru[h] = list(vec)
            self._query_lru.move_to_end(h)
            if len(self._query_lru) > _QUERY_LRU_MAXSIZE:
                self._query_lru.popitem(last=False)
        return vec
