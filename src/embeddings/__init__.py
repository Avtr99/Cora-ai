"""Embeddings package — pluggable provider factory."""

from .embedding_cache import CachedEmbeddings
from .provider_factory import create_embeddings

__all__ = ["CachedEmbeddings", "create_embeddings"]
