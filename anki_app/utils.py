"""Shared filename and HTTP header helpers."""

import re
from pathlib import Path
from urllib.parse import quote


_INVALID_FILENAME_CHARS = re.compile(r'[\x00-\x1f<>:"/\\|?*]')


def sanitize_filename(name: str, *, default: str, max_length: int = 100) -> str:
    """Return a Windows-safe filename stem stripped of control and reserved characters."""
    cleaned = _INVALID_FILENAME_CHARS.sub("_", name).strip(" .")[:max_length]
    return cleaned or default


def safe_stem(filename: str, *, default: str, max_length: int = 100) -> str:
    """Extract and sanitize the filename stem from a raw client-supplied path."""
    stem = Path(filename.replace("\\", "/")).stem
    return sanitize_filename(stem, default=default, max_length=max_length)


def content_disposition(filename: str, *, fallback: str) -> str:
    """Build an RFC 5987 Content-Disposition attachment header value."""
    encoded = quote(filename)
    return f'attachment; filename="{fallback}"; filename*=UTF-8\'\'{encoded}'
