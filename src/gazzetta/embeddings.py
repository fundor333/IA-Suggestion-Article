"""Text embeddings.

Everything runs locally. The default backend uses fastembed (ONNX Runtime, no PyTorch)
with a small multilingual model, because the owner reads and writes both Italian and
English. A dependency-free hashing backend is available for tests and tiny machines.

Every backend returns L2-normalised float32 rows, so a dot product is a cosine similarity.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

import numpy as np
from numpy.typing import NDArray

if TYPE_CHECKING:
    from fastembed import TextEmbedding

    from gazzetta.storage import Storage

logger = logging.getLogger(__name__)

HASHING_MODEL = "hashing"

# Some models expect an instruction-style prefix for the text being embedded.
# Gazzetta compares documents with documents, so the "document" form is used on both sides.
_DOCUMENT_PREFIXES: tuple[tuple[str, str], ...] = (
    ("intfloat/multilingual-e5", "passage: "),
    ("google/embeddinggemma", "title: none | text: "),
)

_TOKEN = re.compile(r"[^\W_]{2,}", re.UNICODE)


def l2_normalize(matrix: NDArray[np.floating]) -> NDArray[np.float32]:
    """Scale each row to unit length (zero rows stay zero)."""
    matrix = np.asarray(matrix, dtype=np.float32)
    if matrix.size == 0:
        return matrix
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return matrix / norms


@runtime_checkable
class Embedder(Protocol):
    """Turns texts into unit-length vectors."""

    @property
    def model_name(self) -> str:
        """Identifier of the model, part of the cache key."""
        ...

    def embed(self, texts: Sequence[str]) -> NDArray[np.float32]:
        """Embed ``texts`` into a ``(len(texts), dim)`` array."""
        ...


class HashingEmbedder:
    """Bag-of-words feature hashing: no model download, purely lexical similarity.

    Useful in tests and as a baseline in ``gazzetta evaluate``; the multilingual models
    are much better at matching meaning across words and languages.
    """

    def __init__(self, dim: int = 512) -> None:
        self.dim = dim

    @property
    def model_name(self) -> str:
        """Identifier of the model, part of the cache key."""
        return f"{HASHING_MODEL}-{self.dim}"

    def embed(self, texts: Sequence[str]) -> NDArray[np.float32]:
        """Embed ``texts`` by hashing their lower-cased tokens into ``dim`` buckets."""
        matrix = np.zeros((len(texts), self.dim), dtype=np.float32)
        for row, text in enumerate(texts):
            for token in _TOKEN.findall(text.lower()):
                digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
                value = int.from_bytes(digest, "little")
                sign = 1.0 if value & 1 else -1.0
                matrix[row, (value >> 1) % self.dim] += sign
        return l2_normalize(matrix)


class FastEmbedEmbedder:
    """Local ONNX embeddings through fastembed. The model is downloaded on first use."""

    def __init__(
        self,
        model_name: str,
        *,
        cache_dir: Path | None = None,
        batch_size: int = 64,
        threads: int | None = None,
    ) -> None:
        self._model_name = model_name
        self._cache_dir = cache_dir
        self._batch_size = batch_size
        self._threads = threads
        self._model: TextEmbedding | None = None
        self._prefix = next((prefix for name, prefix in _DOCUMENT_PREFIXES if model_name.startswith(name)), "")

    @property
    def model_name(self) -> str:
        """Identifier of the model, part of the cache key."""
        return self._model_name

    def _load(self) -> TextEmbedding:
        if self._model is None:
            # Imported lazily: loading ONNX Runtime takes a moment and most commands never embed.
            from fastembed import TextEmbedding  # noqa: PLC0415

            logger.info("Loading embedding model %s", self._model_name)
            self._model = TextEmbedding(
                model_name=self._model_name,
                cache_dir=str(self._cache_dir) if self._cache_dir else None,
                threads=self._threads,
            )
        return self._model

    def embed(self, texts: Sequence[str]) -> NDArray[np.float32]:
        """Embed ``texts`` with the configured model."""
        if not texts:
            return np.zeros((0, 0), dtype=np.float32)
        model = self._load()
        documents = [self._prefix + text for text in texts]
        vectors = list(model.embed(documents, batch_size=self._batch_size))
        return l2_normalize(np.vstack(vectors).astype(np.float32))


def cache_key(model_name: str, text: str) -> str:
    """Key of a vector in the cache: the model and the exact text it was computed from."""
    return hashlib.sha256(f"{model_name}\x00{text}".encode()).hexdigest()


class CachedEmbedder:
    """Wraps an embedder with the SQLite cache, so each text is embedded once per model."""

    def __init__(self, inner: Embedder, storage: Storage) -> None:
        self._inner = inner
        self._storage = storage

    @property
    def model_name(self) -> str:
        """Identifier of the wrapped model."""
        return self._inner.model_name

    def embed(self, texts: Sequence[str]) -> NDArray[np.float32]:
        """Embed ``texts``, computing only the ones missing from the cache."""
        if not texts:
            return np.zeros((0, 0), dtype=np.float32)
        keys = [cache_key(self.model_name, text) for text in texts]
        vectors = self._storage.get_vectors(keys)
        missing = {key: text for key, text in zip(keys, texts, strict=True) if key not in vectors}
        if missing:
            logger.debug("Embedding %d new texts with %s", len(missing), self.model_name)
            fresh = self._inner.embed(list(missing.values()))
            computed = {key: np.asarray(row, dtype=np.float32) for key, row in zip(missing, fresh, strict=True)}
            self._storage.put_vectors(self.model_name, computed)
            vectors.update(computed)
        return np.vstack([vectors[key] for key in keys]).astype(np.float32, copy=False)


def build_embedder(model_name: str, *, cache_dir: Path | None, batch_size: int, threads: int | None) -> Embedder:
    """Create the backend for ``model_name`` (``hashing`` or a fastembed model)."""
    if model_name == HASHING_MODEL or model_name.startswith(f"{HASHING_MODEL}-"):
        _, _, dim = model_name.partition("-")
        return HashingEmbedder(int(dim) if dim else 512)
    return FastEmbedEmbedder(model_name, cache_dir=cache_dir, batch_size=batch_size, threads=threads)
