"""The chunk being filled, and the state db that says what has already left.

Files are appended to ``root/chunk.open`` as tar members in place (no second copy). Each append is
recorded in ``pending`` with the chunk's size after it, so an interrupted run truncates back to the
last whole file and goes on. ``moved`` holds the newest version of each package that has left; its
rows are written only after the chunk holding them has been moved to the outbox.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import tarfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO, Callable

from .config import Config
from .format import MESSAGE, FileEntry, Final, Message

SCHEMA = """
CREATE TABLE IF NOT EXISTS moved (repo TEXT, name TEXT, version TEXT, path TEXT, sha256 TEXT,
  chunk TEXT, moved_at TEXT, PRIMARY KEY (repo, name));
CREATE TABLE IF NOT EXISTS pending (path TEXT PRIMARY KEY, sha256 TEXT, size INT, repo TEXT,
  name TEXT, version TEXT, end_offset INT);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


class State:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        self.db.executescript(SCHEMA)

    def get(self, key: str, default: str | None = None) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    def set(self, key: str, value: str | None) -> None:
        if value is None:
            self.db.execute("DELETE FROM meta WHERE key = ?", (key,))
        else:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))

    def done(self) -> set[tuple[str, str]]:
        """(sha256, path) of every file that left or is in the open chunk."""
        rows = self.db.execute("SELECT sha256, path FROM moved UNION SELECT sha256, path FROM pending")
        return set(rows.fetchall())

    def commit(self) -> None:
        self.db.commit()


def _member(f: BinaryIO, name: str, src: BinaryIO, size: int) -> None:
    ti = tarfile.TarInfo(name)
    ti.size, ti.mtime, ti.mode = size, int(time.time()), 0o644
    f.write(ti.tobuf(format=tarfile.PAX_FORMAT))
    shutil.copyfileobj(src, f, 1 << 20)
    f.write(b"\0" * (-size % 512))


def reset(cfg: Config, state: State, aur: bool) -> None:
    """Forget what was shipped: the next sync sends everything again, as a full snapshot."""
    state.db.execute("DELETE FROM moved")
    state.db.execute("DELETE FROM pending")
    for k in ("last_id", "last_stamp", "aur_state", "shipping", "resent_from", "stale") + (("aur_builds",) if aur else ()):
        state.set(k, None)
    state.commit()
    (cfg.root / "chunk.open").unlink(missing_ok=True)
    shutil.rmtree(cfg.root / "messages", ignore_errors=True)  # chunks from before can't be resent
    if aur:
        shutil.rmtree(cfg.root / "aur", ignore_errors=True)


def resend(cfg: Config, state: State, name: str) -> list[str]:
    """Forget that chunk `name` left: the next sync sends its packages again, as they are upstream now.

    The next snapshot is base full, which the receiver builds on whatever it has published, so it
    must carry everything the receiver may lack: the lost chunk's whole snapshot (a full base drops
    what the receiver had gathered of it) and all shipped since. Returns the chunks forgotten."""
    Chunk(cfg, state, lambda _: None)  # finish an interrupted ship first, so its rows are in moved
    msgs = cfg.root / "messages"
    if not (msgs / f"{name}.json").is_file():
        raise ValueError(f"no chunk {name} shipped (since the last reset)")
    shipped = sorted((Message.model_validate_json(p.read_text()) for p in msgs.glob("*.json")),
                     key=lambda m: m.chunk)
    i = [m.chunk for m in shipped].index(name)
    while i > 0 and shipped[i - 1].final is None:  # back to the first chunk of its snapshot
        i -= 1
    forget = [m.chunk for m in shipped[i:]]
    state.db.executemany("DELETE FROM moved WHERE chunk = ?", [(c,) for c in forget])
    # the next snapshot id must still sort after every id shipped (see sync)
    state.set("resent_from", state.get("resent_from") or state.get("last_id"))
    state.set("last_id", None)  # base full
    state.set("stale", json.dumps(sorted(set(json.loads(state.get("stale", "[]") or "[]")) | set(forget))))
    state.commit()
    return forget


class Chunk:
    def __init__(self, cfg: Config, state: State, log: Callable[[str], None]):
        self.cfg, self.state, self.log = cfg, state, log
        self.path = cfg.root / "chunk.open"
        self.magic = cfg.chunk_magic.encode()
        self.base = state.get("last_id", "full") or "full"
        self._recover()

    def _recover(self) -> None:
        shipping = self.state.get("shipping")
        if shipping:
            part = self.cfg.outbox / f"{shipping}.part"
            if not self.path.exists():  # the move finished (it removes the source last): it left
                if part.exists():  # killed between the move and the rename
                    os.replace(part, self.cfg.outbox / shipping)
                self._commit(shipping)
            else:  # it never left: no trace of it, and its number goes to the next chunk
                part.unlink(missing_ok=True)  # a half-finished copy
                (self.cfg.root / "messages" / f"{shipping}.json").unlink(missing_ok=True)
                self.state.set("seq", str(int(self.state.get("seq", "1") or 1) - 1))
            self.state.set("shipping", None)
            self.state.commit()
        if self.path.exists():
            end = self.state.db.execute("SELECT max(end_offset) FROM pending").fetchone()[0]
            os.truncate(self.path, end or len(self.magic))
        else:
            self.path.write_bytes(self.magic)
            self.state.db.execute("DELETE FROM pending")
            self.state.commit()

    @property
    def size(self) -> int:
        return self.path.stat().st_size

    def empty(self) -> bool:
        return self.state.db.execute("SELECT count(*) FROM pending").fetchone()[0] == 0

    def add(self, src_dir: Path, entries: list[FileEntry]) -> None:
        """Append these files (paths relative to src_dir) as one unit; ship when the limit is hit."""
        total = sum((src_dir / e.path).stat().st_size for e in entries)
        if not self.empty() and self.size + total > self.cfg.chunk_limit:
            self.ship()  # a file over the limit goes alone
        with open(self.path, "ab") as f:
            for e in entries:
                p = src_dir / e.path
                with open(p, "rb") as src:
                    _member(f, e.path, src, p.stat().st_size)
            f.flush()
            end = f.tell()
        self.state.db.executemany(
            "INSERT OR REPLACE INTO pending VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(e.path, e.sha256, e.size, e.repo, e.name, e.version, end) for e in entries])
        self.state.commit()
        if self.size >= self.cfg.chunk_limit:
            self.ship()

    def ship(self, final: Final | None = None) -> str:
        """Close the chunk with its message.json, move it to the outbox, start the next one."""
        if self.cfg.outbox_wait:  # first, so a kill while waiting leaves the open chunk as it was
            told = False
            while self.cfg.outbox.is_dir() and any(p.name.endswith(self.cfg.chunk_suffix)
                                                   for p in self.cfg.outbox.iterdir()):
                if not told:
                    self.log(f"waiting for the outbox to empty ({self.cfg.outbox}/)")
                    told = True
                time.sleep(2)
        seq = int(self.state.get("seq", "0") or 0) + 1
        # the UTC time keeps names unique (and in order) even after a reset starts seq over
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        name = f"{self.cfg.chunk_prefix}{stamp}-{seq:06d}{self.cfg.chunk_suffix}"
        rows = self.state.db.execute(
            "SELECT path, sha256, size, repo, name, version FROM pending ORDER BY end_offset").fetchall()
        files = [FileEntry(path=r[0], sha256=r[1], size=r[2], repo=r[3], name=r[4], version=r[5]) for r in rows]
        stale = json.loads(self.state.get("stale", "[]") or "[]")  # set by resend until its snapshot ships
        msg = Message(chunk=name, base=self.base, files=files, final=final, stale=stale).model_dump_json(indent=1).encode()
        with open(self.path, "ab") as f:
            _member(f, MESSAGE, io.BytesIO(msg), len(msg))
            f.write(b"\0" * 1024)  # end of archive
            f.flush()
            os.fsync(f.fileno())
        size = self.size
        msgs = self.cfg.root / "messages"
        msgs.mkdir(exist_ok=True)
        (msgs / f"{name}.json").write_bytes(msg)
        self.state.set("seq", str(seq))
        self.state.set("shipping", name)
        self.state.commit()
        self.cfg.outbox.mkdir(parents=True, exist_ok=True)
        part = self.cfg.outbox / f"{name}.part"
        shutil.move(self.path, part)  # copies across filesystems; the rename makes it appear whole
        os.replace(part, self.cfg.outbox / name)
        self._commit(name)
        self.path.write_bytes(self.magic)
        self.log(f"chunk {name}: {len(files)} files, {size / 2**20:.1f} MiB -> {self.cfg.outbox}/")
        return name

    def _commit(self, name: str) -> None:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.state.db.execute(
            "INSERT INTO moved SELECT repo, name, version, path, sha256, ?, ? FROM pending "
            "WHERE name != '' ORDER BY end_offset "
            "ON CONFLICT (repo, name) DO UPDATE SET version = excluded.version, path = excluded.path, "
            "sha256 = excluded.sha256, chunk = excluded.chunk, moved_at = excluded.moved_at", (name, now))
        self.state.db.execute("DELETE FROM pending")
        self.state.set("shipping", None)
        self.state.commit()
