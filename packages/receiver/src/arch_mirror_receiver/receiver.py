"""Chunks from the inbox -> verified snapshots in ROOT/snapshots, ROOT/current pointing at the newest.

The inbox is only read. Which chunks were applied (or rejected) is kept in ROOT/receiver.db, keyed
by name, size and mtime: a chunk that changes (re-sent, or still arriving) is looked at again.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tarfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from pydantic import ValidationError

from .config import Config
from .format import MESSAGE, FileEntry, Final, Message, parse_db, safe_member
from .ui import Snapshot, write_site

SCHEMA = """
CREATE TABLE IF NOT EXISTS chunks (name TEXT PRIMARY KEY, size INT, mtime_ns INT, status TEXT,
  detail TEXT, at TEXT);
CREATE TABLE IF NOT EXISTS hashes (key TEXT PRIMARY KEY, sha256 TEXT);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


class Rejected(Exception):
    """The chunk is bad as it is (until it changes)."""


class Waiting(Exception):
    """The chunk is fine but can't go in yet (its base snapshot isn't here yet)."""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Receiver:
    def __init__(self, cfg: Config, log: Callable[[str], None]):
        self.cfg, self.log = cfg, log
        cfg.root.mkdir(parents=True, exist_ok=True)
        (cfg.root / "snapshots").mkdir(exist_ok=True)
        self.db = sqlite3.connect(cfg.root / "receiver.db")
        self.db.executescript(SCHEMA)
        self.incoming = cfg.root / "snapshots/.incoming"
        self.unpack = cfg.root / ".unpack"

    # -- state -------------------------------------------------------------------------------
    def meta(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str | None) -> None:
        if value is None:
            self.db.execute("DELETE FROM meta WHERE key = ?", (key,))
        else:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))
        self.db.commit()

    def current_id(self) -> str:
        cur = self.cfg.root / "current"
        return os.readlink(cur).rsplit("/", 1)[-1] if cur.is_symlink() else "none"

    def sha256(self, p: Path) -> str:
        """sha256 of p, read only once per dev:inode, mtime and size (snapshots hardlink)."""
        st = p.stat()
        key = f"{st.st_dev}:{st.st_ino}:{st.st_mtime_ns}:{st.st_size}"
        row = self.db.execute("SELECT sha256 FROM hashes WHERE key = ?", (key,)).fetchone()
        if row:
            return row[0]
        h = hashlib.sha256()
        with open(p, "rb") as f:
            while b := f.read(1 << 20):
                h.update(b)
        self.remember(p, h.hexdigest())
        return h.hexdigest()

    def remember(self, p: Path, sha: str) -> None:
        st = p.stat()
        self.db.execute("INSERT OR REPLACE INTO hashes VALUES (?, ?)",
                        (f"{st.st_dev}:{st.st_ino}:{st.st_mtime_ns}:{st.st_size}", sha))

    # -- inbox -------------------------------------------------------------------------------
    def scan(self) -> bool:
        """Apply every new chunk in the inbox; publish if a snapshot became complete. True if published."""
        applied = False
        for p in sorted(self.cfg.inbox.iterdir()):
            if not p.name.endswith(self.cfg.chunk_suffix) or not p.is_file():
                continue
            st = p.stat()
            row = self.db.execute("SELECT size, mtime_ns, status FROM chunks WHERE name = ?", (p.name,)).fetchone()
            if row and row[2] == "stale":
                continue  # a resend replaced it
            if row and row[:2] == (st.st_size, st.st_mtime_ns) and row[2] in ("ok", "bad"):
                continue
            if time.time() - st.st_mtime < self.cfg.settle_seconds:
                continue  # may still be arriving
            try:
                n = self.apply(p)
                status, detail = "ok", f"{n} files"
                applied = True
                self.log(f"{p.name}: {n} files in")
            except Waiting as e:
                status, detail = "waiting", str(e)
                if not row or row[2] != "waiting":
                    self.log(f"{p.name}: waiting: {e}")
            except (Rejected, tarfile.TarError, ValidationError, EOFError) as e:
                status, detail = "bad", str(e).splitlines()[0][:500]
                self.log(f"{p.name}: rejected: {detail}")
            self.db.execute("INSERT OR REPLACE INTO chunks VALUES (?, ?, ?, ?, ?, ?)",
                            (p.name, st.st_size, st.st_mtime_ns, status, detail, now()))
            self.db.commit()
        if applied or self.meta("retry_publish"):
            return self.try_publish()
        return False

    def apply(self, path: Path) -> int:
        """Check one chunk against its message.json, then add its files to the incoming snapshot."""
        shutil.rmtree(self.unpack, ignore_errors=True)
        self.unpack.mkdir()
        got: dict[str, str] = {}
        msg = None
        with open(path, "rb") as f:
            if f.read(4) != self.cfg.chunk_magic.encode():
                raise Rejected(f"not a chunk: does not start with {self.cfg.chunk_magic!r}")
            with tarfile.open(fileobj=f, mode="r|") as t:
                for m in t:
                    if not m.isfile() or not safe_member(m.name) or m.name in got:
                        raise Rejected(f"unexpected member {m.name!r}")
                    src = t.extractfile(m)
                    assert src is not None
                    if m.name == MESSAGE:
                        msg = Message.model_validate_json(src.read())
                        continue
                    dest = self.unpack / m.name
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    h = hashlib.sha256()
                    with open(dest, "wb") as out:
                        while b := src.read(1 << 20):
                            h.update(b)
                            out.write(b)
                    got[m.name] = h.hexdigest()
        if msg is None:
            raise Rejected("no message.json (truncated?)")
        want = {e.path: e.sha256 for e in msg.files}
        if got != want:
            bad = sorted(set(got) ^ set(want)) + sorted(p for p in got if p in want and got[p] != want[p])
            raise Rejected(f"files not as message.json says: {', '.join(bad[:5])}")
        if msg.stale:  # a resend: what it replaces must never go in, whenever it turns up
            self.db.executemany("INSERT INTO chunks (name, status, detail, at) VALUES (?, 'stale', ?, ?) "
                                "ON CONFLICT (name) DO UPDATE SET status = 'stale', detail = excluded.detail "
                                "WHERE status != 'ok'", [(c, f"replaced by {msg.chunk}", now()) for c in msg.stale])
            self.db.commit()
        self._start(msg.base)
        for p, sha in got.items():
            dest = self.incoming / p
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(self.unpack / p, dest)  # replaces, never writes through a hardlink
            self.remember(dest, sha)
        if msg.final:
            self.set_meta("final", msg.final.model_dump_json())
        chunks = json.loads(self.meta("incoming_chunks") or "[]") + [msg.chunk]
        self.set_meta("incoming_chunks", json.dumps(chunks))
        (self.cfg.root / "messages").mkdir(exist_ok=True)
        (self.cfg.root / "messages" / f"{path.name}.json").write_text(msg.model_dump_json(indent=1))
        shutil.rmtree(self.unpack, ignore_errors=True)
        return len(got)

    def _start(self, base: str) -> None:
        """Make sure incoming is a copy of the snapshot this chunk was made for."""
        cur = self.current_id()
        if self.incoming.is_dir() and self.meta("incoming_base") == base:
            return
        if base not in ("full", cur):
            raise Waiting(f"made for snapshot {base}, this mirror is at {cur}")
        shutil.rmtree(self.incoming, ignore_errors=True)
        if cur != "none":
            shutil.copytree(self.cfg.root / "current", self.incoming, copy_function=os.link)
            for f in ("index.html", "style.css", "snapshot.json"):
                (self.incoming / f).unlink(missing_ok=True)
        else:
            self.incoming.mkdir()
        for k in ("final", "incoming_chunks"):
            self.set_meta(k, None)
        self.set_meta("incoming_base", base)

    # -- publish -----------------------------------------------------------------------------
    def try_publish(self) -> bool:
        raw = self.meta("final")
        if not raw or not self.incoming.is_dir():
            return False
        final = Final.model_validate_json(raw)
        keep = set(final.manifest)
        for p in [p for p in self.incoming.rglob("*") if p.is_file()]:
            if str(p.relative_to(self.incoming)) not in keep:
                p.unlink()  # old package versions
        bad, pkgs = self.verify(final)
        if bad:
            self.log(f"snapshot {final.id}: {len(bad)} files missing or bad, current left unchanged; "
                     f"waiting for more chunks: {', '.join(bad[:5])}")
            self.set_meta("retry_publish", "1")
            return False
        self.publish(final, pkgs)
        return True

    def verify(self, final: Final) -> tuple[list[str], dict[str, list[FileEntry]]]:
        """Every file in the manifest is there, and every package has its db's sha256."""
        bad = [p for p in final.manifest if not (self.incoming / p).is_file()]
        pkgs: dict[str, list[FileEntry]] = {}
        for r in final.repos:
            db = self.incoming / r / "os/x86_64" / f"{r}.db"
            if not db.is_file():
                continue  # already in bad
            pkgs[r] = parse_db(db, r)
            for e in pkgs[r]:
                p = self.incoming / e.path
                if p.is_file() and self.sha256(p) != e.sha256:
                    bad.append(e.path)
                    p.unlink()
        self.db.commit()
        return bad, pkgs

    def publish(self, final: Final, pkgs: dict[str, list[FileEntry]]) -> None:
        root = self.cfg.root
        # a published snapshot is never replaced (current may point at it): a repeat id, e.g. after
        # the downloader was reset, gets the next free suffix
        sid, n = final.id, 2
        while (root / "snapshots" / sid).exists():
            sid, n = f"{final.id.split('r')[0]}r{n}", n + 1
        final = final.model_copy(update={"id": sid})
        prev: dict[tuple[str, str], str] = {}
        if (root / "current").is_dir():
            for r in final.repos:
                db = root / "current" / r / "os/x86_64" / f"{r}.db"
                if db.is_file():
                    prev.update({(e.repo, e.name): e.version for e in parse_db(db, r)})
        snap = Snapshot.build(final, pkgs, prev, json.loads(self.meta("incoming_chunks") or "[]"),
                              self.cfg, sorted(p.name for p in (root / "snapshots").iterdir()
                                               if not p.name.startswith(".")))
        write_site(self.incoming, snap, self.cfg)
        dest = root / "snapshots" / final.id
        self.incoming.rename(dest)
        os.utime(dest)  # kept snapshots are pruned oldest-published first
        tmp = root / "current.new"
        tmp.unlink(missing_ok=True)
        tmp.symlink_to(f"snapshots/{final.id}")
        tmp.replace(root / "current")
        snaps = sorted((p for p in (root / "snapshots").iterdir() if not p.name.startswith(".")),
                       key=lambda p: p.stat().st_mtime)
        for old in snaps[:-self.cfg.keep]:
            shutil.rmtree(old)
        for k in ("final", "incoming_base", "incoming_chunks", "retry_publish"):
            self.set_meta(k, None)
        self.log(f"current = {final.id} (upstream {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(final.stamp))}), "
                 f"{sum(len(v) for v in pkgs.values())} packages")
