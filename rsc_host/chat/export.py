"""The one-click export (EX0-EX4, FE2-FE5): everything on the robot in one zip.

Standard library only (EX1). :func:`build` runs on a worker thread, never on
the event loop, and builds the zip as a temporary file in the state folder::

    manifest.json              {robot, host_version, startup_count, made_at, measure, waiting}
    timing/startup-NNNN-PP.jsonl   every timing log file, as is
    chats.db                   a snapshot made with SQLite's backup API
    chats.json                 every chat, its messages and their files' paths
    files/<chat id>/<name>     every stored file; a repeated name gets " (2)"

**Consistent while an answer is written.** The snapshot is taken on its own
connection in one backup step, which reads the database as of one moment (WAL
lets the chat's writer carry on meanwhile). ``chats.json`` and ``files/`` are
read from that snapshot, so all three agree. The snapshot is switched out of WAL
so the ``chats.db`` in the zip is one self-contained file.

**Room (C10).** The export needs room on top of the 200 MB floor: checked before
the snapshot (for the snapshot) and again before the zip (for the zip, at its
uncompressed size). Running out anyway is :class:`ExportSpaceError` too. Its
temporary files are removed whatever happens, and any left by a crash are
removed at the next start (:func:`remove_leftovers`, Kevin, 21 Nov).

Files never sent are in no chat, so they aren't exported.
"""
from __future__ import annotations

import errno
import json
import logging
import sqlite3
import time
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from rsc_host.state import FREE_FLOOR_MB, free_mb

log = logging.getLogger(__name__)

MIB = 1024 * 1024
MIME = "application/zip"
_PART_GLOB = "export-*.part"
_COPY_BYTES = 256 * 1024


class ExportSpaceError(Exception):
    """Not enough room for the export above the floor (``storage_low``)."""


@dataclass(frozen=True)
class Manifest:
    robot: str
    host_version: str
    startup_count: int
    made_at: float
    measure: bool
    waiting: bool


def zip_name(startup_count: int, local: time.struct_time) -> str:
    """FE4: the start count is right even when the clock isn't."""
    return f"rsc-export-s{startup_count:04d}-{time.strftime('%Y%m%d-%H%M', local)}.zip"


def remove_leftovers(state_dir: Path) -> None:
    for path in Path(state_dir).glob(_PART_GLOB):
        try:
            path.unlink()
            log.info("removed an export's leftover %s", path.name)
        except OSError as exc:
            log.warning("could not remove %s: %s", path, exc)


def _room(state_dir: Path, needed: int) -> None:
    space = free_mb(state_dir)
    if space is None or space * MIB - needed < FREE_FLOOR_MB * MIB:
        raise ExportSpaceError(
            f"Not enough space for the export: it needs {needed // MIB + 1} MB"
            f" on top of the {FREE_FLOOR_MB} MB floor"
        )


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def snapshot(db_path: Path, dest: Path) -> None:
    """A consistent copy of ``db_path`` through SQLite's backup API."""
    src = sqlite3.connect(str(db_path), timeout=5.0)
    try:
        dst = sqlite3.connect(str(dest))
        try:
            src.backup(dst)  # one step: one read transaction, one moment
            dst.execute("PRAGMA journal_mode=DELETE")
        finally:
            dst.close()
    finally:
        src.close()


def _unique(name: str, taken: set[str]) -> str:
    """``notes.md``, then ``notes (2).md``; compared without case, as Windows
    and macOS unzip."""
    candidate, n = name, 1
    pure = PurePosixPath(name)
    while candidate.casefold() in taken:
        n += 1
        candidate = f"{pure.stem} ({n}){pure.suffix}"
    taken.add(candidate.casefold())
    return candidate


def _read_chats(conn: sqlite3.Connection) -> tuple[list[dict[str, Any]], list[tuple[int, str]]]:
    """``chats.json``'s chats, and (rowid, path in the zip) of every file to copy."""
    chats: list[dict[str, Any]] = []
    copies: list[tuple[int, str]] = []
    for cid, title, created_at, updated_at in conn.execute(
        "SELECT id, title, created_at, updated_at FROM conversations ORDER BY created_at, id"
    ).fetchall():
        taken: set[str] = set()
        files: dict[int, list[dict[str, Any]]] = {}
        for rowid, mid, fid, name, mime, size, readable, read_chars, deleted in conn.execute(
            "SELECT rowid, message_id, id, name, mime, size, readable, read_chars, deleted"
            " FROM files WHERE conversation_id=? ORDER BY message_id, position",
            (cid,),
        ).fetchall():
            path = None
            if not deleted:
                path = f"files/{cid}/{_unique(name, taken)}"
                copies.append((rowid, path))
            files.setdefault(mid, []).append({
                "id": fid, "name": name, "mime": mime, "size": size,
                "readable": bool(readable), "read_chars": read_chars,
                "deleted": bool(deleted), "path": path,
            })
        messages = [
            {
                "id": mid, "turn_id": turn_id, "role": role, "text": text,
                "status": status, "reason": reason, "truncated": bool(truncated),
                "source": source, "created_at": m_created, "files": files.get(mid, []),
            }
            for mid, turn_id, role, text, status, reason, truncated, source, m_created
            in conn.execute(
                "SELECT id, turn_id, role, text, status, reason, truncated, source, created_at"
                " FROM messages WHERE conversation_id=? ORDER BY id",
                (cid,),
            ).fetchall()
        ]
        chats.append({
            "id": cid, "title": title, "created_at": created_at, "last_at": updated_at,
            "messages": messages,
        })
    return chats, copies


def build(state_dir: Path, db_path: Path, manifest: Manifest) -> Path:
    """Build the zip in the state folder; returns its path (the caller sends
    and deletes it). Raises :class:`ExportSpaceError` when there's no room."""
    state_dir = Path(state_dir)
    tag = uuid.uuid4().hex
    snap = state_dir / f"export-{tag}.db.part"
    out = state_dir / f"export-{tag}.zip.part"
    logs = sorted((state_dir / "logs").glob("*.jsonl"))
    try:
        db_bytes = _size(db_path) + _size(db_path.with_name(db_path.name + "-wal"))
        _room(state_dir, db_bytes)
        snapshot(db_path, snap)

        conn = sqlite3.connect(str(snap))
        try:
            chats, copies = _read_chats(conn)
            chats_json = json.dumps({"chats": chats}, ensure_ascii=False, indent=1).encode()
            file_bytes = conn.execute(
                "SELECT COALESCE(SUM(size), 0) FROM files"
                " WHERE message_id IS NOT NULL AND deleted=0"
            ).fetchone()[0]
            _room(state_dir, sum(_size(p) for p in logs) + _size(snap) + file_bytes
                  + len(chats_json))
            with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("manifest.json", json.dumps(manifest.__dict__, indent=1))
                for path in logs:
                    try:
                        zf.writestr(f"timing/{path.name}", path.read_bytes())
                    except FileNotFoundError:
                        continue
                for rowid, arcname in copies:
                    with conn.blobopen("files", "data", rowid, readonly=True) as blob, \
                            zf.open(arcname, "w", force_zip64=True) as dest:
                        while chunk := blob.read(_COPY_BYTES):
                            dest.write(chunk)
                zf.write(snap, "chats.db")  # only read above, so unchanged
                zf.writestr("chats.json", chats_json)
        finally:
            conn.close()
        return out
    except OSError as exc:
        out.unlink(missing_ok=True)
        if exc.errno in (errno.ENOSPC, errno.EDQUOT):
            raise ExportSpaceError("The robot ran out of space while exporting") from exc
        raise
    except sqlite3.OperationalError as exc:
        out.unlink(missing_ok=True)
        if "full" in str(exc).lower():
            raise ExportSpaceError("The robot ran out of space while exporting") from exc
        raise
    except BaseException:
        out.unlink(missing_ok=True)
        raise
    finally:
        snap.unlink(missing_ok=True)
