"""sync: what's new upstream (and in the AUR list) leaves through the outbox as chunks."""

from __future__ import annotations

import hashlib
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Iterator

import httpx
from rich.console import Console
from rich.progress import DownloadColumn, Progress, TransferSpeedColumn

from .aur import aur_state, build_aur
from .chunk import Chunk, State
from .config import Config
from .format import FileEntry, Final, parse_db


class UpstreamError(Exception):
    pass


def human(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TiB"


def client(cfg: Config) -> httpx.Client:
    return httpx.Client(headers={"User-Agent": cfg.user_agent}, follow_redirects=True,
                        timeout=httpx.Timeout(30, read=120), transport=httpx.HTTPTransport(retries=3))


def batches(entries: list[FileEntry], limit: int, count: int = 20) -> Iterator[list[FileEntry]]:
    b: list[FileEntry] = []
    for e in entries:
        if b and (sum(x.size for x in b) + e.size > limit or len(b) >= count):
            yield b
            b = []
        b.append(e)
    if b:
        yield b


class Downloader:
    def __init__(self, cfg: Config, console: Console, verbose: bool):
        self.cfg, self.console, self.verbose = cfg, console, verbose
        cfg.root.mkdir(parents=True, exist_ok=True)
        self.state = State(cfg.root / "state.db")
        self.http = client(cfg)

    def log(self, msg: str) -> None:
        self.console.print(f"arch-mirror-downloader: {msg}", markup=False, highlight=False, soft_wrap=True)

    def stamp(self, m: str) -> int | None:
        try:
            r = self.http.get(f"{m}/lastupdate", timeout=60)
            r.raise_for_status()
            return int(r.text.strip())
        except (httpx.HTTPError, ValueError):
            return None

    def _get(self, url: str, dest: Path) -> str:
        """Stream url to dest (via dest.part, replacing); returns its sha256."""
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_name(dest.name + ".part")
        h = hashlib.sha256()
        with self.http.stream("GET", url) as r, open(part, "wb") as f:
            r.raise_for_status()
            for b in r.iter_bytes(1 << 20):
                h.update(b)
                f.write(b)
                if self._progress is not None:
                    self._progress.advance(self._task, len(b))
        part.replace(dest)
        return h.hexdigest()

    _progress: Progress | None = None
    _task = None

    def fetch_dbs(self, m: str, dest: Path) -> int:
        """Every repo's db and files db, all from one upstream state; returns its stamp."""
        for _ in range(6):
            a = self.stamp(m)
            if a is None:
                raise UpstreamError(f"{m}: unreachable")
            for r in self.cfg.repos:
                for f in (f"{r}.db", f"{r}.files"):
                    try:
                        self._get(f"{m}/{r}/os/x86_64/{f}", dest / r / "os/x86_64" / f)
                    except httpx.HTTPError as e:
                        raise UpstreamError(f"{m}: cannot fetch {r}/os/x86_64/{f}: {e}") from e
            b = self.stamp(m)
            if a == b:
                return a
            self.log(f"{m}: upstream changed while fetching the databases ({a} -> {b}); again")
        raise UpstreamError(f"{m}: upstream kept changing")

    def download(self, m: str, batch: list[FileEntry], dest: Path) -> dict[str, FileEntry]:
        """Each package and its .sig, 5 at a time; returns the good ones (package path -> its .sig entry)."""
        def one(e: FileEntry) -> tuple[FileEntry, FileEntry | None]:
            try:
                if self._get(f"{m}/{e.path}", dest / e.path) != e.sha256:
                    self.log(f"  bad checksum: {e.path}")
                    return e, None
                sig = dest / f"{e.path}.sig"
                sha = self._get(f"{m}/{e.path}.sig", sig)
                return e, FileEntry(path=f"{e.path}.sig", sha256=sha, size=sig.stat().st_size, repo=e.repo)
            except httpx.HTTPError as err:
                self.log(f"  failed: {e.path}: {err}")
                return e, None
        with ThreadPoolExecutor(self.cfg.parallel_downloads) as pool:
            return {e.path: s for e, s in pool.map(one, batch) if s is not None}

    def sync(self) -> int:
        """0 = shipped or nothing new, 2 = shipped with AUR failures, 1 = no upstream could do it."""
        have = self.state.get("last_stamp")
        new_state = aur_state(self.cfg)
        for m in self.cfg.upstreams:
            s = self.stamp(m)
            if s is None:
                self.log(f"{m}: unreachable")
                continue
            if have and s < int(have):  # mirrors lag by different amounts; never roll back
                self.log(f"{m}: behind ({s} < {have})")
                continue
            if have and s == int(have) and new_state == self.state.get("aur_state", ""):
                self.log(f"already at upstream state {s}")
                return 0
            try:
                return self.sync_from(m, s, new_state)
            except UpstreamError as e:
                self.log(str(e))
        self.log("no upstream could deliver a complete snapshot; rerun later (it resumes)")
        return 1

    def sync_from(self, m: str, s: int, new_state: str) -> int:
        cfg, root = self.cfg, self.cfg.root
        chunk = Chunk(cfg, self.state, self.log)
        aur_rc = 0
        aur_dir = root / "aur/os/x86_64"
        if cfg.aur:  # first, against upstream now: the databases fetched after are never older
            new = root / "aur.new/os/x86_64"
            if not build_aur(cfg, new, aur_dir, str(s), f"{m}/$repo/os/$arch", self.log, self.verbose):
                aur_rc = 2
            shutil.rmtree(root / "aur", ignore_errors=True)
            (root / "aur.new").rename(root / "aur")
        else:
            shutil.rmtree(root / "aur", ignore_errors=True)

        dbs, dl = root / "dbs", root / "dl"
        for attempt in range(1, 7):
            s = self.fetch_dbs(m, dbs)
            wanted = [e for r in cfg.repos for e in parse_db(dbs / r / "os/x86_64" / f"{r}.db", r)]
            done = self.state.done()
            need = [e for e in wanted if (e.sha256, e.path) not in done]
            total = sum(e.size for e in need)
            self.log(f"{m}: pass {attempt}: {len(need)} packages to move, {human(total)} "
                     f"(chunks of {human(cfg.chunk_limit)})")
            failed = self._move(m, need, total, chunk, dl)
            if failed:
                self.log(f"{m}: pass {attempt}: {failed} downloads failed (upstream moved on?); again")
                continue

            # the last chunk: AUR builds, then the databases, so the receiver never sees dbs before packages
            repos = list(cfg.repos)
            aur = []
            if aur_dir.is_dir():
                repos.append("aur")
                aur = parse_db(aur_dir / "aur.db", "aur")
                for e in aur:
                    if (e.sha256, e.path) not in done:
                        chunk.add(root, [e])
            for r in repos:
                src = root if r == "aur" else dbs
                for f in (f"{r}.db", f"{r}.files"):
                    p = src / r / "os/x86_64" / f
                    sha = hashlib.sha256(p.read_bytes()).hexdigest()
                    chunk.add(src, [FileEntry(path=f"{r}/os/x86_64/{f}", sha256=sha, size=p.stat().st_size, repo=r)])
            manifest = sorted({e.path for e in wanted} | {f"{e.path}.sig" for e in wanted} | {e.path for e in aur}
                              | {f"{r}/os/x86_64/{r}.{k}" for r in repos for k in ("db", "files")})
            last = self.state.get("last_id", "") or ""
            sid = str(s)
            if last.split("r")[0] == sid:  # same upstream state rebuilt (AUR list or PKGBUILD changed)
                n = int(last.split("r")[1]) if "r" in last else 1
                sid = f"{s}r{n + 1}"
            chunk.ship(Final(id=sid, stamp=s, repos=repos, manifest=manifest))
            keep = set(manifest)
            stale = [(p,) for (p,) in self.state.db.execute("SELECT path FROM moved") if p not in keep]
            self.state.db.executemany("DELETE FROM moved WHERE path = ?", stale)  # gone from the repos
            self.state.set("last_id", sid)
            self.state.set("last_stamp", str(s))
            self.state.set("aur_state", new_state)
            self.state.commit()
            self.log(f"shipped snapshot {sid} (upstream {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(s))})")
            return aur_rc
        raise UpstreamError(f"{m}: no complete pass after 6 tries")

    def _move(self, m: str, need: list[FileEntry], total: int, chunk: Chunk, dl: Path) -> int:
        """Download need in batches into dl and pack each good file (+ .sig) into the chunk."""
        failed = done = 0
        progress = Progress(*Progress.get_default_columns()[:-1], DownloadColumn(), TransferSpeedColumn(),
                            console=self.console, disable=not self.verbose, transient=True)
        with progress:
            self._progress, self._task = (progress, progress.add_task("download", total=total)) if self.verbose else (None, None)
            try:
                for batch in batches(need, self.cfg.batch_size):
                    shutil.rmtree(dl, ignore_errors=True)
                    good = self.download(m, batch, dl)
                    for e in batch:
                        if e.path in good:
                            chunk.add(dl, [e, good[e.path]])
                            if self.verbose:
                                self.log(f"  + {e.path}")
                        else:
                            failed += 1
                    done += sum(e.size for e in batch)
                    if not self.verbose:
                        self.log(f"[{human(done)} / {human(total)}] chunk at {human(chunk.size)}")
            finally:
                self._progress = None
                shutil.rmtree(dl, ignore_errors=True)
        return failed
