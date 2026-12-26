"""Per-session semantic vector store for uploaded documents.

Chunks uploaded file text, embeds via Neuro embedder, and retrieves
relevant passages via cosine similarity. Falls back gracefully to
verbatim injection when disabled or unavailable.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from reasoner.core.ports.file_search_port import FileChunk
from reasoner.core.settings import settings
from reasoner.uploader import UPLOAD_DIR
from reasoner.utils.atomic_file import atomic_write_text

logger = logging.getLogger(__name__)

# ── Chunking defaults (overridable via settings) ──
_DEFAULT_CHUNK_SIZE = 1000
_DEFAULT_CHUNK_OVERLAP = 200
_MAX_TOTAL_RETRIEVE_CHUNKS = 20


def _write_sidecar(path: Path, sidecar: dict[str, Any]) -> None:
    """Serialise, encrypt and write one sidecar. Blocking: call it from a worker thread."""
    from reasoner.security.encryption import get_encryption_service

    payload = get_encryption_service().encrypt(json.dumps(sidecar, default=str))
    atomic_write_text(path, json.dumps({"encrypted": True, "payload": payload}))


def _load_chunks(sidecars: list[tuple[str, Path]]) -> list[tuple[str, dict[str, Any]]]:
    """Read, decrypt and parse the sidecars. Blocking: call it from a worker thread."""
    all_chunks: list[tuple[str, dict[str, Any]]] = []
    for fid, path in sidecars:
        if not path.exists():
            logger.debug("No vector sidecar for %s", fid)
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if raw.get("encrypted"):
                from reasoner.security.encryption import get_encryption_service

                sidecar = json.loads(get_encryption_service().decrypt(raw["payload"]))
            else:
                # Legacy plaintext sidecar (no "encrypted" flag) -- read
                # unchanged, no migration required.
                sidecar = raw
            all_chunks.extend((fid, chunk) for chunk in sidecar.get("chunks", []))
        except Exception as exc:
            logger.warning("Failed to load sidecar for %s: %s", fid, exc)
    return all_chunks


def _rank(
    query_embedding: list[float], all_chunks: list[tuple[str, dict[str, Any]]], top_k: int
) -> list[tuple[float, str, str]]:
    """Score every chunk against the query. Blocking: call it from a worker thread."""
    scored = []
    for fid, chunk in all_chunks:
        emb = chunk.get("embedding")
        # Another length means another model (the embedder fell back): the two
        # vector spaces share nothing, and a score would be noise.
        if not emb or len(emb) != len(query_embedding):
            continue
        scored.append((_cosine_similarity(query_embedding, emb), fid, chunk["text"]))
    scored.sort(key=lambda x: x[0], reverse=True)
    return scored[: min(top_k, _MAX_TOTAL_RETRIEVE_CHUNKS)]


@dataclass(frozen=True)
class ChunkResult:
    chunks: list[str]
    # True when the text was longer than the character budget, so only its
    # first DOCUMENT_INDEX_MAX_CHARS characters are searchable.
    truncated: bool


def _chunk_text(text: str, size: int, overlap: int, max_chars: int | None = None) -> ChunkResult:
    """Split the first ``max_chars`` characters of text into overlapping chunks.

    A character budget, not a chunk count (DAT-8, decision Q8): the old
    500-chunk cap cut a document at a length that depended on the chunk
    settings and said so only in a log line. The loop also used to emit a
    last chunk that was a suffix of the one before it; it now stops at the
    chunk that reaches the end.

    Args:
        text: Source text.
        size: Target chunk size in characters.
        overlap: Overlap between consecutive chunks. Capped at half the
            size, since an overlap of ``size`` or more would step by one
            character and embed the budget once per character.
        max_chars: Character budget; ``settings.DOCUMENT_INDEX_MAX_CHARS``
            when None.
    """
    budget = settings.DOCUMENT_INDEX_MAX_CHARS if max_chars is None else max_chars
    body = text[:budget]
    step = max(1, size - min(overlap, size // 2))
    chunks: list[str] = []
    idx = 0
    while idx < len(body):
        end = idx + size
        chunks.append(body[idx:end])
        if end >= len(body):
            break
        idx += step
    return ChunkResult(chunks, len(text) > budget)


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    """Compute cosine similarity between two vectors."""
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(x * x for x in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


class DocumentVectorStore:
    """Lightweight per-session vector store using JSON sidecars.

    No external DB dependency. Embeddings are stored as
    `{UPLOAD_DIR}/{file_id}.vectors.json`.
    """

    def __init__(self, embedder: Any | None = None):
        self._embedder = embedder
        self._lock = asyncio.Lock()

    def _get_embedder(self) -> Any:
        """Lazy-load Neuro embedder to avoid circular imports at module load."""
        if self._embedder is not None:
            return self._embedder
        try:
            from reasoner.neuro.config import load_config, western_embedding_config
            from reasoner.neuro.providers import create_resilient_embedding

            embedding = load_config().embedding
            # A file is embedded at upload, before anyone picks a Western-only run, and
            # its query must use the same model: every run gets the Western embedder.
            # An operator's own provider (a local one, say) stays: its text must not leave it.
            if embedding.primary.provider == "openrouter":
                embedding = western_embedding_config(embedding)
            self._embedder = create_resilient_embedding(embedding)
            logger.info("DocumentVectorStore loaded embedder: %s", self._embedder.active_label)
        except Exception as exc:
            logger.warning("Failed to load Neuro embedder for document indexing: %s", exc)
            self._embedder = None
        return self._embedder

    def _sidecar_path(self, file_id: str) -> Path:
        return UPLOAD_DIR / f"{file_id}.vectors.json"

    async def index_file(
        self,
        file_id: str,
        text: str,
        chunk_size: int | None = None,
        chunk_overlap: int | None = None,
    ) -> int:
        """Chunk and embed a document, writing embeddings to a JSON sidecar.

        Args:
            file_id: The uploaded file's UUID.
            text: Extracted text content.
            chunk_size: Chunk size override.
            chunk_overlap: Overlap override.

        Returns:
            Number of chunks created.
        """
        embedder = self._get_embedder()
        if embedder is None:
            logger.warning("No embedder available; skipping document indexing for %s", file_id)
            return 0

        size = chunk_size or settings.DOCUMENT_CHUNK_SIZE or _DEFAULT_CHUNK_SIZE
        overlap = chunk_overlap or settings.DOCUMENT_CHUNK_OVERLAP or _DEFAULT_CHUNK_OVERLAP
        chunked = _chunk_text(text, size, overlap)
        chunks = chunked.chunks
        if not chunks:
            return 0

        logger.info("Indexing %s into %d chunks (size=%d, overlap=%d)", file_id, len(chunks), size, overlap)

        # Embed chunks in parallel batches to avoid overwhelming the API
        batch_size = 8
        embeddings: list[list[float]] = []
        successful_chunks = []
        for i in range(0, len(chunks), batch_size):
            batch = chunks[i : i + batch_size]
            try:
                batch_embeddings_raw = await asyncio.gather(
                    *[embedder.embed(chunk) for chunk in batch],
                    return_exceptions=True
                )
                for chunk, res in zip(batch, batch_embeddings_raw, strict=False):
                    if isinstance(res, BaseException):
                        logger.warning("Embedding chunk failed for %s: %s", file_id, res)
                    else:
                        embeddings.append(res)
                        successful_chunks.append(chunk)
            except Exception as exc:
                logger.warning("Embedding batch failed for %s: %s", file_id, exc)
                return 0

        chunks = successful_chunks

        sidecar = {
            "file_id": file_id,
            "chunk_count": len(chunks),
            "chunk_size": size,
            "chunk_overlap": overlap,
            "truncated": chunked.truncated,
            "chunks": [
                {"text": chunk, "embedding": emb}
                for chunk, emb in zip(chunks, embeddings, strict=False)
            ],
        }

        # PER-9: the file may have been deleted while it was being embedded.
        # Checked before the write and again after it, because delete_file
        # removes meta.json first: a delete that lands between the two checks
        # is seen by the second one, so no orphan sidecar outlives its upload.
        from reasoner.infrastructure.uploader import _get_upload_meta

        if _get_upload_meta(file_id) is None:
            logger.info("Upload %s was deleted during indexing; not writing vectors", file_id)
            return 0
        path = self._sidecar_path(file_id)
        try:
            await asyncio.to_thread(_write_sidecar, path, sidecar)
        except Exception as exc:
            logger.error("Failed to write vector sidecar for %s: %s", file_id, exc)
            return 0
        if _get_upload_meta(file_id) is None:
            path.unlink(missing_ok=True)
            return 0

        logger.info("Indexed %s: %d chunks embedded", file_id, len(chunks))
        return len(chunks)

    async def retrieve(
        self,
        query: str,
        file_ids: list[str],
        top_k: int = 5,
        user_id: str | None = None,
    ) -> list[str]:
        """Retrieve the top-k most relevant chunks for a query.

        Args:
            query: The search query (typically the user's problem/prompt).
            file_ids: List of uploaded file IDs to search.
            top_k: Number of chunks to return.

        Returns:
            List of chunk texts, ordered by relevance.
        """
        return [text for _, _, text in await self._scored(query, file_ids, top_k, user_id)]

    async def search_chunks(
        self,
        file_ids: list[str],
        query: str,
        top_k: int = 5,
        user_id: str | None = None,
    ) -> list[FileChunk]:
        """FileSearchPort for the research flow, with the same owner check.

        This replaced infrastructure/prism/file_search.py, which read
        sidecars by bare file id: no owner check, and no decryption, so it
        returned another tenant's legacy plaintext chunks and nothing for any
        new (encrypted) upload.
        """
        return [
            FileChunk(file_id=fid, content=text, score=score)
            for score, fid, text in await self._scored(query, file_ids, top_k, user_id)
        ]

    async def _scored(
        self, query: str, file_ids: list[str], top_k: int, user_id: str | None
    ) -> list[tuple[float, str, str]]:
        # Sidecars contain extracted user content.  Never retrieve them for an
        # unscoped request; callers without an authenticated owner can still
        # use the pipeline's explicit attachment fallback path.
        if not user_id:
            logger.warning("Refusing unscoped document-vector retrieval")
            return []

        from reasoner.infrastructure.uploader import _get_upload_meta

        authorized_file_ids = [
            fid for fid in file_ids
            if isinstance(fid, str)
            and (_get_upload_meta(fid) or {}).get("user_id") == user_id
        ]
        if not authorized_file_ids:
            return []

        embedder = self._get_embedder()
        if embedder is None:
            logger.warning("No embedder available; cannot retrieve document chunks.")
            return []

        # Read, decrypt and parse the sidecars in one worker-thread call.
        all_chunks = await asyncio.to_thread(
            _load_chunks, [(fid, self._sidecar_path(fid)) for fid in authorized_file_ids]
        )

        if not all_chunks:
            return []

        # Embed query
        try:
            query_embedding = await embedder.embed(query)
        except Exception as exc:
            logger.warning("Query embedding failed: %s", exc)
            return []

        return await asyncio.to_thread(_rank, query_embedding, all_chunks, top_k)

    def delete_index(self, file_id: str) -> bool:
        """Delete a document's vector sidecar."""
        path = self._sidecar_path(file_id)
        if path.exists():
            try:
                path.unlink()
                return True
            except Exception as exc:
                logger.warning("Failed to delete sidecar for %s: %s", file_id, exc)
        return False
