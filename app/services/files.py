"""File-type rules, filename cleaning and content validation for uploads."""

from __future__ import annotations

import hashlib
import re
import unicodedata

# extension -> (label, category, content type)
FILE_TYPES: dict[str, tuple[str, str, str]] = {
    "pdf": ("PDF", "pdf", "application/pdf"),
    "doc": ("Word", "doc", "application/msword"),
    "docx": ("Word", "doc", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    "odt": ("Text", "doc", "application/vnd.oasis.opendocument.text"),
    "txt": ("Text", "doc", "text/plain"),
    "md": ("Markdown", "doc", "text/markdown"),
    "xls": ("Excel", "sheet", "application/vnd.ms-excel"),
    "xlsx": ("Excel", "sheet", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    "ods": ("Sheet", "sheet", "application/vnd.oasis.opendocument.spreadsheet"),
    "csv": ("CSV", "sheet", "text/csv"),
    "ppt": ("PowerPoint", "slides", "application/vnd.ms-powerpoint"),
    "pptx": ("PowerPoint", "slides", "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
    "odp": ("Slides", "slides", "application/vnd.oasis.opendocument.presentation"),
    "png": ("PNG", "image", "image/png"),
    "jpg": ("JPEG", "image", "image/jpeg"),
    "jpeg": ("JPEG", "image", "image/jpeg"),
    "gif": ("GIF", "image", "image/gif"),
    "webp": ("WebP", "image", "image/webp"),
    "zip": ("ZIP", "archive", "application/zip"),
}

CATEGORIES: dict[str, str] = {
    "pdf": "PDF",
    "doc": "Documents",
    "sheet": "Spreadsheets",
    "slides": "Presentations",
    "image": "Images",
    "archive": "Archives",
}

# Types the browser can safely display inline from S3.
PREVIEWABLE = {"pdf", "png", "jpg", "jpeg", "gif", "webp", "txt"}

_ZIP = (b"PK\x03\x04", b"PK\x05\x06")
_OLE = (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",)  # legacy Office (.doc/.xls/.ppt)

# File signatures ("magic bytes") - stops e.g. an .exe renamed to .pdf.
SIGNATURES: dict[str, tuple[bytes, ...]] = {
    "pdf": (b"%PDF-",),
    "png": (b"\x89PNG\r\n\x1a\n",),
    "jpg": (b"\xff\xd8\xff",),
    "jpeg": (b"\xff\xd8\xff",),
    "gif": (b"GIF87a", b"GIF89a"),
    "docx": _ZIP, "xlsx": _ZIP, "pptx": _ZIP, "zip": _ZIP,
    "odt": _ZIP, "ods": _ZIP, "odp": _ZIP,
    "doc": _OLE, "xls": _OLE, "ppt": _OLE,
}
TEXT_TYPES = {"txt", "md", "csv"}

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_WHITESPACE_CONTROLS = re.compile(r"[\t\r\n\v\f]+")


def _strip_controls(value: str) -> str:
    """Turn tabs/newlines into spaces, drop every other control character."""
    return _CONTROL_CHARS.sub("", _WHITESPACE_CONTROLS.sub(" ", value))


def extensions_for(category: str) -> list[str]:
    return [ext for ext, (_, cat, _) in FILE_TYPES.items() if cat == category]


def file_label(extension: str) -> str:
    return FILE_TYPES.get(extension, (extension.upper(), "other", ""))[0]


def file_category(extension: str) -> str:
    return FILE_TYPES.get(extension, ("", "other", ""))[1]


def content_type_for(extension: str) -> str:
    return FILE_TYPES.get(extension, ("", "", "application/octet-stream"))[2]


def get_extension(filename: str) -> str:
    if "." not in filename:
        return ""
    return filename.rsplit(".", 1)[1].lower().strip()


def clean_filename(raw: str | None, max_length: int = 200) -> str:
    """Return a display-safe filename (no paths, control chars or excess whitespace).

    The display name is only stored in the database; the S3 key is a UUID, so
    nothing a user types ever becomes part of an S3 path.
    """
    name = unicodedata.normalize("NFC", raw or "")
    name = name.replace("\\", "/").split("/")[-1]  # drop any client-side path
    name = _strip_controls(name)
    name = re.sub(r"\s+", " ", name).strip().strip(".")
    if len(name) > max_length:
        ext = get_extension(name)
        stem = name[: max_length - len(ext) - 1].rstrip()
        name = f"{stem}.{ext}" if ext else name[:max_length]
    return name


def clean_folder_name(raw: str | None) -> str:
    name = _strip_controls(raw or "").replace("/", "-").replace("\\", "-")
    return re.sub(r"\s+", " ", name).strip()[:100]


def normalize_tags(raw: str | None) -> str:
    """'Tax, 2024 , tax,  Receipts' -> 'tax, 2024, receipts' (max 10 tags, 30 chars each)."""
    seen: list[str] = []
    for part in (raw or "").split(","):
        tag = re.sub(r"\s+", " ", _strip_controls(part)).strip().lower()[:30]
        if tag and tag not in seen:
            seen.append(tag)
    return ", ".join(seen[:10])


def hash_and_measure(stream, chunk_size: int = 1024 * 1024) -> tuple[int, str, bytes]:
    """Return (size_in_bytes, sha256_hex, first_bytes) and rewind the stream."""
    stream.seek(0)
    digest = hashlib.sha256()
    size = 0
    head = b""
    while True:
        chunk = stream.read(chunk_size)
        if not chunk:
            break
        if not head:
            head = chunk[:8192]
        digest.update(chunk)
        size += len(chunk)
    stream.seek(0)
    return size, digest.hexdigest(), head


def content_matches_extension(extension: str, head: bytes) -> bool:
    if extension in TEXT_TYPES:
        return b"\x00" not in head
    if extension == "webp":
        return head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    signatures = SIGNATURES.get(extension)
    if signatures is None:
        return False
    return any(head.startswith(sig) for sig in signatures)


def human_size(num_bytes: int | None) -> str:
    size = float(num_bytes or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"
