"""Conservative native Chrome download reconciliation (extension mode only)."""
import asyncio
import re
import time
import unicodedata
from pathlib import Path

import pymupdf

from .documents import MAX_PDF_BYTES, MAX_PAGES


def normalized(value: str) -> str:
    return re.sub(r"[^\w]+|_", "", unicodedata.normalize("NFKC", value).casefold())


def matching_paths(directory: Path, title: str) -> set[Path]:
    expected = normalized(title)
    if len(expected) < 4 or not directory.is_dir():
        return set()
    # Inspect only filenames corresponding to the selected paper, not other downloads.
    return {path for path in directory.glob("*.pdf")
            if expected in normalized(path.stem) and path.is_file() and not path.is_symlink()}


def verified_bytes(path: Path, title: str, started_ns: int) -> bytes | None:
    try:
        before = path.stat()
        if before.st_mtime_ns < started_ns - 1_000_000_000 or not 1 <= before.st_size <= MAX_PDF_BYTES:
            return None
        content = path.read_bytes()
        after = path.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns) or len(content) != before.st_size:
            return None
        if b"%PDF-" not in content[:1024]:
            return None
        with pymupdf.open(stream=content, filetype="pdf") as pdf:
            if pdf.needs_pass or not 1 <= pdf.page_count <= MAX_PAGES:
                return None
            first = (pdf.metadata or {}).get("title", "") + " " + pdf[0].get_text()
            if normalized(title) not in normalized(first):
                return None
        return content
    except (OSError, ValueError, RuntimeError, pymupdf.FileDataError):
        return None


async def find_native_pdf(directory: Path, title: str, before: set[Path], started_ns: int,
                          timeout: float = 8.0) -> bytes | None:
    deadline = time.monotonic() + timeout
    while True:
        candidates = sorted(matching_paths(directory, title) - before)
        verified = [content for path in candidates if (content := verified_bytes(path, title, started_ns)) is not None]
        if len(verified) == 1:
            return verified[0]
        if len(verified) > 1 or time.monotonic() >= deadline:
            return None
        await asyncio.sleep(.4)
