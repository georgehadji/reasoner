"""
Reasoner - File Upload Module
Handles file uploads and text extraction from PDF, TXT, DOCX files.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import sys
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from reasoner.core.constants_limits import DOCUMENT_PARSE_MEMORY_LIMIT_BYTES, UPLOAD_MAX_FILE_BYTES
from reasoner.core.degrade import degraded
from reasoner.core.settings import settings
from reasoner.infrastructure.documents import parse_worker
from reasoner.infrastructure.documents.parse_worker import PARSERS
from reasoner.utils.atomic_file import atomic_write_text, locked, read_json_or_quarantine


# Content-hash deduplication index, scoped per tenant: {user_id: {sha256: file_id}}.
# Anonymous uploads (user_id is None) are never written here and never
# deduplicated -- there's no stable identity to scope a match against, and
# matching them against each other (or against a real tenant) would leak
# one caller's file_id/existence to another (security-remediation-plan.md
# Phase 4 item 1: this was previously a single global {sha256: file_id}
# index shared across every tenant).
#
# It lives in UPLOAD_DIR beside the files it points at. It used to live in the
# package directory, which every deploy replaces (PER-8). It only deduplicates;
# quota usage is in upload_usage_repo, not derived from this file.
def _hash_index_path() -> Path:
    return UPLOAD_DIR / ".upload_hash_index.json"


def _load_hash_index() -> dict[str, dict[str, str]]:
    index: object
    index, quarantined = read_json_or_quarantine(_hash_index_path(), {})
    if quarantined:
        degraded("upload.hash_index", None, exc=ValueError("corrupt hash index quarantined"))
    # Migrate a pre-Phase-4 flat {sha256: file_id} index by discarding
    # it rather than guessing an owner for old entries -- the first
    # re-upload of each file simply re-indexes itself under the
    # correct tenant; no data is lost, only a handful of one-time
    # re-extractions.
    if not isinstance(index, dict) or not all(isinstance(v, dict) for v in index.values()):
        return {}
    return index


def _record_hash(user_id: str, content_hash: str, file_id: str) -> None:
    # Read-modify-write under the lock: two uploads used to each load the
    # index, and the slower save dropped the faster one's entry.
    path = _hash_index_path()
    with locked(path):
        index = _load_hash_index()
        index.setdefault(user_id, {})[content_hash] = file_id
        atomic_write_text(path, json.dumps(index))


def _forget_hash(user_id: str, file_id: str) -> None:
    """Drop *file_id* from the user's dedup entries; drop the user once empty.

    Without this a deleted file -- and an erased account -- kept the user id
    and a content hash of every upload in the index forever.
    """
    path = _hash_index_path()
    with locked(path):
        index = _load_hash_index()
        hashes = index.get(user_id)
        if not hashes or file_id not in hashes.values():
            return
        kept = {h: f for h, f in hashes.items() if f != file_id}
        if kept:
            index[user_id] = kept
        else:
            del index[user_id]
        atomic_write_text(path, json.dumps(index))

logger = logging.getLogger(__name__)


def _encrypt_bytes(content: bytes) -> bytes:
    """Encrypt file content for storage, using the same at-rest encryption
    port already used by ``postgres_store.py``
    (``core.ports.crypto_port.EncryptionPort``).

    Returns the encrypted token encoded as UTF-8 bytes -- ``encrypt()``
    returns a text token, and callers here write/read raw bytes either way.
    """
    from reasoner.security.encryption import get_encryption_service

    return get_encryption_service().encrypt(content).encode("utf-8")


def _decrypt_bytes(data: bytes) -> bytes:
    """Inverse of ``_encrypt_bytes``. Only called when the file's own
    ``.meta.json`` says ``encrypted: true`` -- legacy plaintext uploads
    never reach this function, so no migration of old files is required."""
    from reasoner.security.encryption import get_encryption_service

    return get_encryption_service().decrypt_bytes(data.decode("utf-8"))


# Upload storage directory. UPLOAD_STORAGE_DIR lets a deployment point this
# at a mounted volume (the installed package dir is replaced on every
# container redeploy). Empty keeps the historical in-package default so
# local dev/tests are unaffected when it's unset.
# A bare token: no separator or dot, so an id cannot name a file outside UPLOAD_DIR. The
# API schema (api/schemas.py FileId) is stricter still, for ids that arrive in a request.
_UPLOAD_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")

UPLOAD_DIR = (
    Path(settings.UPLOAD_STORAGE_DIR)
    if settings.UPLOAD_STORAGE_DIR
    else Path(__file__).parent / "uploads"
)
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

# Maximum file size (50MB)
MAX_FILE_SIZE = UPLOAD_MAX_FILE_BYTES

# Supported file extensions
SUPPORTED_EXTENSIONS = {".txt", ".pdf", ".docx", ".md", ".png", ".jpg", ".jpeg", ".webp"}
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}

# MIME-type to extension mapping for validation
MIME_TYPE_MAP: dict[str, set[str]] = {
    # libmagic reports Markdown as text/plain.
    "text/plain": {".txt", ".md"},
    "text/markdown": {".md"},
    "application/pdf": {".pdf"},
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": {".docx"},
    "image/png": {".png"},
    "image/jpeg": {".jpg", ".jpeg"},
    "image/webp": {".webp"},
}

# Optional MIME-type validation via libmagic
try:
    import magic
    _MAGIC_AVAILABLE = True
except ImportError:
    _MAGIC_AVAILABLE = False
    logger.warning("python-magic not available — upload MIME-type validation disabled")


def _get_file_extension(filename: str) -> str:
    """Get the file extension from filename."""
    return Path(filename).suffix.lower()


def _is_allowed_file(filename: str) -> bool:
    """Check if file type is allowed."""
    return _get_file_extension(filename) in SUPPORTED_EXTENSIONS


def _extract_txt(content: bytes) -> str:
    """Extract text from plain text file."""
    return content.decode("utf-8", errors="replace")


_PARSE_WORKER = Path(parse_worker.__file__)


async def _parse_in_child(kind: str, content: bytes) -> str:
    """Parse a PDF/DOCX in a child process that a timeout or cancel kills."""
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, str(_PARSE_WORKER), kind, str(DOCUMENT_PARSE_MEMORY_LIMIT_BYTES),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except NotImplementedError as exc:
        # A Windows selector loop cannot spawn subprocesses. Dev-only: the
        # parse still runs, off the loop, but a timeout can no longer kill it.
        degraded("upload.parse_subprocess", None, exc=exc)
        return await asyncio.to_thread(PARSERS[kind], content)
    try:
        out, err = await proc.communicate(content)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode != 0:
        # The traceback's last line ("PdfReadError: ..."), or the exit code
        # when the child was killed (memory cap) before it could write one.
        lines = err.decode("utf-8", errors="replace").strip().splitlines()
        reason = lines[-1][:300] if lines else f"parser exited with {proc.returncode}"
        logger.warning("%s extraction failed: %s", kind.upper(), reason)
        return f"[{kind.upper()} extraction failed: {reason}]"
    return out.decode("utf-8", errors="replace")


def _extract_md(content: bytes) -> str:
    """Extract text from markdown file."""
    return content.decode("utf-8", errors="replace")


async def _extract_image(
    content: bytes, filename: str, on_described: Callable[[], None] | None = None
) -> str:
    """Extract description from image via vision model captioning.

    ``on_described`` is called once the vision call has returned, so a caller that
    billed for it can keep the charge whatever fails afterwards (audit 8 WS3-15).
    """
    # Defer import to avoid circular dependencies at module load time
    try:
        from reasoner.infrastructure.llm.extraction import describe_image
        description = await describe_image(content, filename)
        if on_described is not None:
            on_described()
        return description
    except Exception as e:
        logger.error(f"Image description failed: {e}")
        return f"[Image description failed: {e}]"


async def _ocr_image(content: bytes, filename: str) -> str:
    """Extract verbatim text from image via OCR-optimized model."""
    try:
        from reasoner.infrastructure.llm.extraction import ocr_image
        return await ocr_image(content, filename)
    except Exception as e:
        logger.error(f"Image OCR failed: {e}")
        return f"[Image OCR failed: {e}]"


# Prefixes of the bracketed placeholder strings this module returns in place of
# extracted text (errors, unavailable features, timeouts, the scanned-PDF notice).
_EXTRACTION_NOTICE_PREFIXES = (
    "[PDF extraction",
    "[DOCX extraction",
    "[Image description failed",
    "[Image OCR failed",
    "[Unsupported file type",
    "[Document extraction timed out",
    "[Scanned PDF:",
)
_MAX_EXTRACTION_NOTICE_LEN = 500


def is_extraction_notice(text: str) -> bool:
    """True when ``text`` is only a placeholder from this module, not content.

    Deliberately narrow: the whole text must be one short bracketed message
    starting with a known prefix, so a real document that merely mentions one
    of these phrases is never treated as a notice.
    """
    stripped = text.strip()
    return (
        len(stripped) <= _MAX_EXTRACTION_NOTICE_LEN
        and stripped.endswith("]")
        and stripped.startswith(_EXTRACTION_NOTICE_PREFIXES)
    )


# Returned (and compared against) when a PDF has no usable text layer and page
# OCR cannot run. Neutral on purpose: it is user-visible and may be stored as
# document content, so it must not leak build/licensing details.
SCANNED_PDF_OCR_UNAVAILABLE = (
    "[Scanned PDF: no text layer could be extracted and OCR is unavailable]"
)


async def _ocr_scanned_pdf(content: bytes, max_pages: int = 3) -> str:
    """Render PDF pages to images and OCR them.

    DEGRADED CAPABILITY: this previously rasterized PDF pages to PNG via
    PyMuPDF (``fitz``) so scanned/image-only PDFs could be OCR'd. PyMuPDF is
    AGPL-3.0/commercial-dual-licensed and was replaced by pypdf
    (BSD-3-Clause) — see requirements.txt. pypdf has no PDF-page-rasterization
    API, so there is no drop-in equivalent, and this function can no longer
    render pages to images. It now always returns ``SCANNED_PDF_OCR_UNAVAILABLE``
    (callers fall back to any pypdf text they already have) instead of silently
    returning no text. Text-layer PDF extraction (``parse_worker.parse_pdf``, used for the
    common case) is unaffected.
    """
    logger.warning(
        "Scanned-PDF OCR requested but unavailable: PDF page rasterization "
        "required PyMuPDF (AGPL-3.0), which was removed in favor of pypdf "
        "(BSD-3-Clause); pypdf cannot render PDF pages to images."
    )
    return SCANNED_PDF_OCR_UNAVAILABLE


async def _pdf_text_or_ocr(content: bytes, force_ocr: bool) -> str:
    """pypdf text layer, falling back to OCR when it is short or OCR is forced.

    The pypdf text is never discarded: when OCR is unavailable, any text pypdf
    did extract is returned in preference to the unavailable notice, and a real
    pypdf error is returned as-is rather than being masked by that notice.
    """
    text = await _parse_in_child("pdf", content)
    if text.startswith("[PDF extraction"):  # a parse error notice: keep it
        return text
    if not force_ocr and len(text.strip()) >= 50:
        return text
    ocr_text = await _ocr_scanned_pdf(content)
    if ocr_text != SCANNED_PDF_OCR_UNAVAILABLE:
        return ocr_text
    return text if text.strip() else ocr_text


async def _extract_text_unbounded(
    content: bytes,
    filename: str,
    *,
    force_ocr: bool = False,
    on_described: Callable[[], None] | None = None,
) -> str:
    """
    Extract text content from a file based on its extension.

    Args:
        content: Raw file content bytes
        filename: Original filename to determine file type
        force_ocr: If True, use OCR instead of standard extraction for images and PDFs

    Returns:
        Extracted text content
    """
    ext = _get_file_extension(filename)

    match ext:
        case ".txt":
            return _extract_txt(content)
        case ".md":
            return _extract_md(content)
        case ".pdf":
            return await _pdf_text_or_ocr(content, force_ocr)
        case ".docx":
            return await _parse_in_child("docx", content)
        case ".png" | ".jpg" | ".jpeg" | ".webp":
            if force_ocr:
                return await _ocr_image(content, filename)
            return await _extract_image(content, filename, on_described)
        case _:
            return f"[Unsupported file type: {ext}]"


async def extract_text(
    content: bytes,
    filename: str,
    *,
    force_ocr: bool = False,
    on_described: Callable[[], None] | None = None,
) -> str:
    """Extract content with a hard per-file parser/OCR timeout."""
    timeout = max(1, settings.DOCUMENT_EXTRACTION_TIMEOUT_SECONDS)
    try:
        return await asyncio.wait_for(
            _extract_text_unbounded(
                content, filename, force_ocr=force_ocr, on_described=on_described
            ),
            timeout=timeout,
        )
    except TimeoutError:
        logger.warning("Document extraction timed out for %s after %ss", filename, timeout)
        return "[Document extraction timed out]"


async def save_uploaded_files(
    files: list[tuple[bytes, str]], user_id: str | None = None, *, force_ocr: bool = False
) -> list[dict[str, Any]]:
    """
    Save multiple uploaded files and extract their text content.

    Args:
        files: List of (content, filename) tuples
        user_id: Owner user ID
        force_ocr: If True, use OCR for images and scanned PDFs

    Returns:
        List of dictionaries with file info and extracted text
    """
    results = []
    for content, filename in files:
        result = await save_uploaded_file(content, filename, user_id=user_id, force_ocr=force_ocr)
        results.append(result)
    return results


async def save_uploaded_file(
    content: bytes,
    filename: str,
    user_id: str | None = None,
    *,
    force_ocr: bool = False,
    on_described: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """
    Save an uploaded file and extract its text content.

    Args:
        content: Raw file content bytes
        filename: Original filename
        force_ocr: If True, use OCR for images and scanned PDFs
        on_described: Called once a billed vision call has returned, even if saving
            then fails (the provider has been paid by then)

    Returns:
        Dictionary with file info and extracted text
    """
    # Validate file type
    if not _is_allowed_file(filename):
        return {
            "success": False,
            "error": f"File type not allowed. Supported: {', '.join(SUPPORTED_EXTENSIONS)}",
        }

    # Validate file size
    if len(content) > MAX_FILE_SIZE:
        return {
            "success": False,
            "error": f"File too large. Maximum size: {MAX_FILE_SIZE // (1024*1024)}MB",
        }

    # Content-hash deduplication -- scoped to this tenant only. Anonymous
    # callers (user_id is None) skip dedup entirely: there's no stable
    # identity to scope a match against.
    content_hash = await asyncio.to_thread(lambda: hashlib.sha256(content).hexdigest())
    hash_index = await asyncio.to_thread(_load_hash_index)
    tenant_hashes = hash_index.get(user_id, {}) if user_id else {}
    existing_id = tenant_hashes.get(content_hash)
    if existing_id:
        meta = _get_upload_meta(existing_id)
        if meta is not None and _is_ready(meta):
            logger.info("Deduplicating upload: hash %s matches existing file %s", content_hash[:16], existing_id)
            # Re-extract text for the new upload context (OCR settings may differ)
            text_content = await extract_text(
                content, filename, force_ocr=force_ocr, on_described=on_described
            )
            return {
                "success": True,
                "file_id": existing_id,
                "filename": filename,
                "size": len(content),
                "mime_type": meta.get("mime_type", "application/octet-stream"),
                "text": text_content,
                "user_id": user_id,
                "deduplicated": True,
                "provenance_report": None,  # scrubbed (if applicable) on the original upload
                "stored_bytes": 0,  # nothing new on disk
            }

    # Extract extension here so it's available for MIME validation below
    ext = _get_file_extension(filename)

    # Validate MIME type (defense against extension spoofing)
    if _MAGIC_AVAILABLE:
        detected_mime = await asyncio.to_thread(magic.from_buffer, content, mime=True)
        allowed_exts = MIME_TYPE_MAP.get(detected_mime, set())
        if ext not in allowed_exts:
            logger.warning(
                "MIME-type mismatch: detected %s for declared extension %s",
                detected_mime,
                ext,
            )
            return {
                "success": False,
                "error": (
                    f"File content does not match extension. "
                    f"Detected: {detected_mime}, expected: {ext}"
                ),
            }
    elif settings.UPLOAD_REQUIRE_MIME_VALIDATION:
        logger.error(
            "Rejecting upload: python-magic is not installed and "
            "UPLOAD_REQUIRE_MIME_VALIDATION=true, so content-vs-extension "
            "validation cannot run."
        )
        return {
            "success": False,
            "error": "Upload validation is unavailable; please try again later.",
        }
    else:
        logger.warning(
            "Skipping MIME-type validation: python-magic not installed and "
            "UPLOAD_REQUIRE_MIME_VALIDATION=false was set explicitly."
        )

    # Generate unique ID and create safe filename
    # FIX BUG-008: Prevent path traversal by using only the extension, not the full filename
    file_id = str(uuid.uuid4())[:12]
    ext = _get_file_extension(filename)

    # CRITICAL: Sanitize extension to prevent path traversal attacks
    # Only allow the last path component and validate it's a simple extension
    if not ext or not re.match(r'^\.[a-zA-Z0-9]+$', ext):
        return {
            "success": False,
            "error": "Invalid file extension",
        }

    # Safe filename: only UUID + validated extension
    safe_filename = f"{file_id}{ext}"
    file_path = UPLOAD_DIR / safe_filename

    # CRITICAL: Verify the resolved path is within UPLOAD_DIR (defense in depth)
    try:
        resolved_path = file_path.resolve()
        resolved_upload_dir = UPLOAD_DIR.resolve()
        if not str(resolved_path).startswith(str(resolved_upload_dir)):
            logger.error(f"Path traversal attempt detected: {filename} -> {file_path}")
            return {
                "success": False,
                "error": "Invalid filename",
            }
    except (OSError, ValueError):
        return {
            "success": False,
            "error": "Invalid filename",
        }

    # Strip C2PA/EXIF/XMP provenance metadata from uploaded images before
    # persisting -- a genuine privacy feature (EXIF GPS coordinates are a
    # real leak), on by default. Runs on the plaintext bytes, before
    # encryption; a scrub failure degrades to the original bytes rather than
    # blocking the upload (see ImageMarkScrubber.scrub's degraded contract).
    provenance_report: dict[str, Any] | None = None
    if ext in IMAGE_EXTENSIONS and settings.WATERMARK_IMAGE_STRIP_UPLOADS:
        try:
            from reasoner.infrastructure.watermark.scrubber import ImageMarkScrubber

            # Off the event loop: the chunk/box walk is pure Python over
            # caller-controlled bytes.
            outcome = await asyncio.to_thread(ImageMarkScrubber().scrub, content)
            if not outcome.degraded:
                content = outcome.data
            provenance_report = outcome.to_dict()
        except Exception as exc:
            logger.warning("Image provenance scrub failed for %s: %s", filename, exc)

    # Detect mime type for the response
    mime_type = {
        ".txt": "text/plain",
        ".md": "text/markdown",
        ".pdf": "application/pdf",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
    }.get(ext, "application/octet-stream")

    # Commit the record first, compensate on failure (PER-9). meta.json is
    # written before any content with status "writing", so every file this
    # upload creates is findable from it, and a failure part-way deletes them
    # all instead of leaving an orphan content file with no owner record.
    # Exclusive create: a 12-char id is only 48 bits, so never trust it to be
    # unused; on collision pick another id instead of overwriting someone's meta.
    file_id, meta_path = await asyncio.to_thread(_reserve_upload_id)
    file_path = UPLOAD_DIR / f"{file_id}{ext}"
    created = (meta_path, file_path, _text_cache_path(file_id))
    try:
        # Persist ownership metadata. "encrypted": True marks that the
        # sibling content file is ciphertext -- read paths branch on this
        # explicit flag rather than guessing from content shape, so files
        # written before this flag existed (no key, or False) keep reading
        # as plaintext with no migration step required.
        meta = {
            "user_id": user_id,
            "filename": filename,
            "mime_type": mime_type,
            "encrypted": True,
            "status": "writing",
        }
        atomic_write_text(meta_path, json.dumps(meta))

        # Save file, encrypted at rest (security-remediation-plan.md Phase 4
        # item 5). Extraction below runs on the original plaintext bytes
        # already in memory, not a decrypt round-trip.
        await asyncio.to_thread(lambda: file_path.write_bytes(_encrypt_bytes(content)))

        # Extract text
        text_content = await extract_text(
            content, filename, force_ocr=force_ocr, on_described=on_described
        )
        # A notice is cached too: uncached, every GET re-ran the failed (paid,
        # unbilled) image description. Indexing below still skips notices.
        await asyncio.to_thread(
            lambda: _text_cache_path(file_id).write_bytes(
                _encrypt_bytes(text_content.encode("utf-8"))
            )
        )

        # DAT-8, decision Q8: semantic search covers only the first
        # DOCUMENT_INDEX_MAX_CHARS characters. Said in the listing and the
        # response, not only in a log line.
        indexed_partially = (
            settings.DOCUMENT_SEMANTIC_RETRIEVAL_ENABLED
            and len(text_content) > settings.DOCUMENT_INDEX_MAX_CHARS
        )
        meta["status"] = "ready"
        meta["indexed_partially"] = indexed_partially
        atomic_write_text(meta_path, json.dumps(meta))

        # Update content-hash index -- only for identified tenants; an
        # anonymous upload is never recorded, so it can never dedupe with
        # (or be matched by) a later upload from anyone.
        if user_id:
            await asyncio.to_thread(_record_hash, user_id, content_hash, file_id)
    except asyncio.CancelledError:
        # A client that drops mid-upload cancels here; the files are not counted
        # against quota while "writing" and nothing else would delete them.
        for path in created:
            path.unlink(missing_ok=True)
        raise
    except Exception as e:
        logger.error(f"File upload failed: {e}")
        for path in created:
            path.unlink(missing_ok=True)
        # The detail is logged above; exception text carries server paths.
        return {
            "success": False,
            "error": "Upload failed",
        }

    # Background: index for semantic retrieval if enabled. Bounded queue,
    # not a raw asyncio.create_task() -- an upload burst can no longer
    # spawn unbounded concurrent indexing tasks (security-remediation-
    # plan.md Phase 4 item 4). A full queue drops the job and logs; the
    # upload above has already succeeded either way. Queued only once
    # meta.json is "ready", since index_file refuses a file without one.
    # Extraction error / "OCR unavailable" placeholders are not document
    # content: don't index them.
    if text_content and not is_extraction_notice(text_content):
        try:
            if settings.DOCUMENT_SEMANTIC_RETRIEVAL_ENABLED:
                from reasoner.infrastructure.documents.index_queue import enqueue_index_job
                enqueue_index_job(file_id, text_content)
        except Exception as e:
            logger.warning("Background document indexing setup failed for %s: %s", file_id, e)

    return {
        "success": True,
        "file_id": file_id,
        "filename": filename,
        "size": len(content),
        "mime_type": mime_type,
        "text": text_content,
        "user_id": user_id,
        "provenance_report": provenance_report,
        "stored_bytes": file_stored_bytes(file_id),
        "indexed_partially": indexed_partially,
    }


# Every file of an upload that counts toward the user's quota: the content
# and both sidecars. meta.json is bookkeeping and is not counted.
_STORED_SUFFIXES = (*sorted(SUPPORTED_EXTENSIONS), ".text.json", ".vectors.json")


def file_stored_bytes(file_id: str) -> int:
    """Bytes one upload occupies on disk, as counted against the quota."""
    total = 0
    for suffix in _STORED_SUFFIXES:
        try:
            total += (UPLOAD_DIR / f"{file_id}{suffix}").stat().st_size
        except FileNotFoundError:
            pass
    return total


def _is_ready(meta: dict) -> bool:
    # Uploads written before the status field existed are complete.
    return bool(meta.get("status", "ready") == "ready")


def _text_cache_path(file_id: str) -> Path:
    # ".json" keeps list_uploads from listing it as a file of its own.
    return UPLOAD_DIR / f"{file_id}.text.json"


def _reserve_upload_id() -> tuple[str, Path]:
    """Claim an unused file id by exclusively creating its meta file."""
    while True:
        file_id = str(uuid.uuid4())[:12]
        meta_path = UPLOAD_DIR / f"{file_id}.meta.json"
        try:
            with open(meta_path, "x", encoding="utf-8") as fh:
                fh.write('{"status": "writing"}')
        except FileExistsError:
            continue
        return file_id, meta_path


def _get_upload_meta(file_id: str) -> dict | None:
    """Read upload metadata if it exists."""
    if not _UPLOAD_ID_RE.fullmatch(file_id):
        return None  # an id with a separator would read a file outside UPLOAD_DIR
    meta_path = UPLOAD_DIR / f"{file_id}.meta.json"
    if meta_path.exists():
        import json
        try:
            return json.loads(meta_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None
    return None


async def get_file_text(file_id: str, user_id: str | None = None) -> str | None:
    """
    Retrieve extracted text from a previously uploaded file.
    
    Args:
        file_id: The file ID returned from save_uploaded_file
        user_id: If provided, enforce ownership check
        
    Returns:
        Extracted text content or None if not found or not authorized
    """
    # Validate file_id to prevent glob injection (e.g., empty string -> '*', '*' -> '**')
    if not file_id or not re.match(r'^[a-f0-9-]+$', file_id):
        return None

    meta = _get_upload_meta(file_id)

    # Ownership check
    if user_id is not None:
        if meta is None or meta.get("user_id") != user_id:
            return None

    # The text extracted at upload. Files from before the cache are re-parsed.
    cached = _text_cache_path(file_id)
    if cached.exists():
        try:
            return _decrypt_bytes(cached.read_bytes()).decode("utf-8")
        except Exception as exc:
            degraded("upload.text_cache", None, exc=exc)

    # Look for exact file by known extensions instead of globbing
    for ext in SUPPORTED_EXTENSIONS:
        f = UPLOAD_DIR / f"{file_id}{ext}"
        if f.exists():
            try:
                raw = f.read_bytes()
                # Legacy plaintext files have no "encrypted" flag (or False)
                # and are read unchanged -- no migration required.
                content = _decrypt_bytes(raw) if meta and meta.get("encrypted") else raw
                return await extract_text(content, f"upload{ext}")
            except Exception as e:
                logger.error(f"Failed to retrieve file {file_id}: {e}")
                return None
    return None


def delete_file(file_id: str, user_id: str | None = None) -> bool:
    """
    Delete an uploaded file and its vector sidecar.

    Args:
        file_id: The file ID to delete
        user_id: If provided, enforce ownership check

    Returns:
        True if deleted, False if not found or not authorized
    """
    # Validate file_id to prevent glob injection
    if not file_id or not re.match(r'^[a-f0-9-]+$', file_id):
        return False

    # Ownership check
    meta = _get_upload_meta(file_id)
    if user_id is not None and (meta is None or meta.get("user_id") != user_id):
        return False
    owner = (meta or {}).get("user_id")

    # meta.json goes first: index_file re-checks it after writing a vector
    # sidecar, so an indexing job racing this delete removes its own sidecar
    # instead of leaving an orphan. Works from a bare file_id too, so files
    # orphaned before PER-9 (no meta.json, no content) can still be cleaned.
    deleted = False
    meta_path = UPLOAD_DIR / f"{file_id}.meta.json"
    if user_id is not None:
        # The owner's delete is decided by meta.json alone: two concurrent deletes
        # both pass the ownership read above, and each used to unlink some path and
        # report success, so the route released the file's size from the quota twice.
        try:
            meta_path.unlink()
        except FileNotFoundError:
            return False
        except OSError as e:
            logger.error(f"Failed to delete {meta_path.name} for {file_id}: {e}")
            return False
        deleted = True
    paths = [] if user_id is not None else [meta_path]
    paths += [UPLOAD_DIR / f"{file_id}{suffix}" for suffix in _STORED_SUFFIXES]
    for path in paths:
        try:
            path.unlink()
            deleted = True
        except FileNotFoundError:
            pass
        except OSError as e:
            logger.error(f"Failed to delete {path.name} for {file_id}: {e}")

    if deleted and owner:
        _forget_hash(owner, file_id)
    return deleted


def list_uploads(
    user_id: str | None = None, *, include_incomplete: bool = False
) -> list[dict[str, Any]]:
    """
    List uploaded files.

    Args:
        user_id: If provided, filter to this user's uploads
        include_incomplete: Also list uploads whose meta.json still says
            "writing" (a crash mid-write). Account deletion must erase those too.

    Returns:
        List of file info dictionaries
    """
    files = []
    for f in UPLOAD_DIR.iterdir():
        if not f.is_file() or f.suffix == ".json":
            continue
        file_id = f.stem[:12]
        meta = _get_upload_meta(file_id)
        if user_id is not None and (meta is None or meta.get("user_id") != user_id):
            continue
        if meta is not None and not include_incomplete and not _is_ready(meta):
            continue  # still being written, or a failed write about to be removed
        stat = f.stat()
        files.append({
            "file_id": file_id,
            "filename": meta.get("filename", f.name[12:]) if meta else f.name[12:],
            "size": stat.st_size,
            "created": stat.st_ctime,
            "indexed_partially": bool(meta and meta.get("indexed_partially")),
        })
    return sorted(files, key=lambda x: x["created"], reverse=True)
