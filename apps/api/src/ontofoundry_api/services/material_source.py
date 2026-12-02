"""Resolve a material's source file, rebuilding it from database chunks if lost.

Chunks are written in the same transaction as the material row, so they are the
durable copy. A deployment whose data directory was not persisted can recover
uploaded text without asking people to upload everything again.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Iterator
from pathlib import Path

from sqlalchemy import select

from ontofoundry_api.db_models import MaterialChunkRecord, MaterialRecord


class MaterialSourceMissing(FileNotFoundError):
    """Neither the source file nor any stored chunk is available."""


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


def iter_material_lines(path: Path, *, chunk_size: int = 65_536) -> Iterator[tuple[int, str]]:
    """Stream `(1-based lineno, line_text)` matching `split_material_lines` without loading the file."""
    lineno = 0
    buf = ""
    with path.open("r", encoding="utf-8-sig", newline="") as source:
        while True:
            chunk = source.read(chunk_size)
            if not chunk:
                if buf:
                    for line in buf.splitlines():
                        lineno += 1
                        yield lineno, line
                break
            buf += chunk
            pieces = buf.splitlines(keepends=True)
            if not pieces:
                buf = ""
                continue
            last = pieces[-1]
            last_stripped = last.splitlines()[0] if last else ""
            last_complete = (len(last_stripped) < len(last)) and not last.endswith("\r")
            ready = pieces if last_complete else pieces[:-1]
            buf = "" if last_complete else last
            for piece in ready:
                lineno += 1
                yield lineno, piece.splitlines()[0]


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
