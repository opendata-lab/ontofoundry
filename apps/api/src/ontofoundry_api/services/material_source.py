"""Resolve a material's source file, rebuilding it from database chunks if lost.

Chunks are written in the same transaction as the material row, so they are the
durable copy. A deployment whose data directory was not persisted can recover
uploaded text without asking people to upload everything again.
"""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Iterator
from pathlib import Path

from sqlalchemy import select

from ontofoundry_api.db_models import MaterialChunkRecord, MaterialRecord

# Exact Unicode line-break set used by Python's `str.splitlines()`.
_LINE_BREAK_RE = re.compile(r"\r\n|[\n\r\x0b\x0c\x1c-\x1e\x85\u2028\u2029]")


class MaterialSourceMissing(FileNotFoundError):
    """Neither the source file nor any stored chunk is available."""


class MaterialLineTooLong(ValueError):
    """A single material line exceeded the configured UTF-8 byte limit."""

    def __init__(self, lineno: int, max_bytes: int):
        super().__init__(f"line {lineno} exceeds {max_bytes} bytes")
        self.lineno = lineno
        self.max_bytes = max_bytes


def split_material_lines(text: str) -> list[str]:
    """Canonical physical line splitting shared by reading, JSON pointers, and evidence checks."""
    return text.splitlines()


def line_start_offsets(text: str) -> list[int]:
    """Character start offset of each 1-based line under `split_material_lines`."""
    offsets: list[int] = []
    pos = 0
    for piece in text.splitlines(keepends=True):
        offsets.append(pos)
        pos += len(piece)
    return offsets


class MaterialLineStream:
    """Linear-time streaming line reader matching `split_material_lines`.

    Lines before `start_line` are counted without retaining their contents in memory.
    Lines at or after `start_line` exceeding `max_line_bytes` (UTF-8) raise
    `MaterialLineTooLong` immediately without scanning the rest of the line.
    Callers may adjust `max_line_bytes` between yielded lines (e.g. to stop early
    once a page already has at least one line).
    """

    def __init__(
        self,
        path: Path,
        *,
        start_line: int = 1,
        max_line_bytes: int | None = None,
        chunk_size: int = 16_384,
    ) -> None:
        self.path = path
        self.start_line = max(1, start_line)
        self.max_line_bytes = max_line_bytes
        self.chunk_size = chunk_size
        self.seen_lines = 0
        self.reached_eof = False

    def __iter__(self) -> Iterator[tuple[int, str]]:
        self.seen_lines = 0
        self.reached_eof = False
        lineno = 1
        pending_cr = False
        has_chars = False
        parts: list[str] = []
        line_bytes = 0
        start_line = self.start_line

        with self.path.open("r", encoding="utf-8-sig", newline="") as source:
            while True:
                chunk = source.read(self.chunk_size)
                if not chunk:
                    if has_chars:
                        self.seen_lines = lineno
                        if lineno >= start_line:
                            yield lineno, "".join(parts)
                    self.reached_eof = True
                    return

                pos = 0
                if pending_cr:
                    pending_cr = False
                    if chunk.startswith("\n"):
                        pos = 1

                chunk_len = len(chunk)
                while pos < chunk_len:
                    match = _LINE_BREAK_RE.search(chunk, pos)
                    if match is None:
                        segment = chunk[pos:]
                        has_chars = True
                        if lineno >= start_line:
                            line_bytes += len(segment.encode("utf-8"))
                            limit = self.max_line_bytes
                            if limit is not None and line_bytes > limit:
                                raise MaterialLineTooLong(lineno, limit)
                            parts.append(segment)
                        break

                    seg_end = match.start()
                    line_text = ""
                    if lineno >= start_line:
                        if seg_end > pos:
                            segment = chunk[pos:seg_end]
                            line_bytes += len(segment.encode("utf-8"))
                            limit = self.max_line_bytes
                            if limit is not None and line_bytes > limit:
                                raise MaterialLineTooLong(lineno, limit)
                            parts.append(segment)
                        if parts:
                            line_text = "".join(parts)
                            parts.clear()
                        line_bytes = 0
                    self.seen_lines = lineno
                    current_lineno = lineno
                    lineno += 1
                    has_chars = False
                    pos = match.end()
                    if pos == chunk_len and match.group(0) == "\r":
                        pending_cr = True
                    if current_lineno >= start_line:
                        yield current_lineno, line_text


def iter_material_lines(
    path: Path,
    *,
    start_line: int = 1,
    max_line_bytes: int | None = None,
    chunk_size: int = 16_384,
) -> MaterialLineStream:
    """Stream `(1-based lineno, line_text)` matching `split_material_lines` without loading the file."""
    return MaterialLineStream(
        path,
        start_line=start_line,
        max_line_bytes=max_line_bytes,
        chunk_size=chunk_size,
    )


def material_source_path(db, settings, material: MaterialRecord) -> Path:
    path = settings.data_dir.resolve() / material.workspace_id / (material.sha256 + ".md")
    if path.is_file():
        return path
    chunks = db.scalars(
        select(MaterialChunkRecord)
        .where(MaterialChunkRecord.material_id == material.id)
        .order_by(MaterialChunkRecord.ordinal)
    ).all()
    if not chunks:
        raise MaterialSourceMissing(material.name)
    data = "".join(chunk.text for chunk in chunks).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix="repair-")
    try:
        with os.fdopen(handle, "wb") as target:
            target.write(data)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return path
