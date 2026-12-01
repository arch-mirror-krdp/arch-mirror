"""sync: what's new upstream (and in the AUR list) leaves through the outbox as chunks."""

from __future__ import annotations

import hashlib
import json
import queue
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
from rich.console import Console
from rich.progress import DownloadColumn, Progress, TransferSpeedColumn

from .aur import build_aur, dependencies, built, entry_name, plan, repo_index, sources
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


class Downloader:
    def __init__(self, cfg: Config, console: Console, verbose: bool):
        self.cfg, self.console, self.verbose = cfg, console, verbose
        cfg.root.mkdir(parents=True, exist_ok=True)
        self.state = State(cfg.root / "state.db")
        self.http = client(cfg)
        self._pace, self._next = threading.Lock(), 0.0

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
                self._throttle(len(b))
                if self._progress is not None:
                    self._progress.advance(self._task, len(b))
        part.replace(dest)
        return h.hexdigest()

    def _throttle(self, n: int) -> None:
        """Hold this download until n more bytes fit under download_limit (shared by all threads)."""
        if not self.cfg.download_limit:
            return
        with self._pace:
            now = time.monotonic()
            self._next = max(self._next, now) + n / self.cfg.download_limit  # idle time earns no burst
            wait = self._next - now
        time.sleep(wait)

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

    def fetch(self, m: str, e: FileEntry, dest: Path) -> FileEntry | None:
        """One package and its .sig into dest; the .sig's entry if the package matches its sha256."""
        try:
            if self._get(f"{m}/{e.path}", dest / e.path) != e.sha256:
                self.log(f"  bad checksum: {e.path}")
                return None
            sig = dest / f"{e.path}.sig"
            sha = self._get(f"{m}/{e.path}.sig", sig)
            return FileEntry(path=f"{e.path}.sig", sha256=sha, size=sig.stat().st_size, repo=e.repo)
        except httpx.HTTPError as err:
            self.log(f"  failed: {e.path}: {err}")
            return None

    def sync(self) -> int:
        """0 = shipped or nothing new, 2 = shipped with AUR failures, 1 = no upstream could do it."""
        have = self.state.get("last_stamp")
        self.src = sources(self.cfg, self.http, self.log)
        new_state = "\n".join(f"{e} {self.src[e]}" for e in self.cfg.aur)
        for m in self.cfg.upstreams:
            s = self.stamp(m)
            if s is None:
                self.log(f"{m}: unreachable")
                continue
            if have and s < int(have):  # mirrors lag by different amounts; never roll back
                self.log(f"{m}: behind ({s} < {have})")
                continue
            # last_id, not have: after a resend it names an older snapshot, and this one must still ship
            last_id = self.state.get("last_id", "") or ""
            if last_id.split("r")[0] == str(s) and new_state == self.state.get("aur_state", ""):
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
        dbs, dl = root / "dbs", root / "dl"
        if cfg.aur:  # first, against upstream now: the databases fetched after are never older
            self.fetch_dbs(m, dbs)  # what the dependencies are at now
            idx = repo_index(dbs, cfg.repos)
            if self.state.get("aur_builds") is None and aur_dir.is_dir():
                # builds from before rebuild tracking existed: take them as current, don't rebuild all
                self.log("aur: recording the existing builds as up to date")
                self.state.set("aur_builds", json.dumps({
                    e: {"source": self.src[e], "failed": False,
                        "deps": dependencies(built(aur_dir, entry_name(e)[0]), idx)}
                    for e in cfg.aur if built(aur_dir, entry_name(e)[0])}))
            records: dict[str, dict] = json.loads(self.state.get("aur_builds", "{}") or "{}")
            todo = plan(cfg, self.src, records, aur_dir, idx, self.log)
            if todo or set(records) != set(cfg.aur) or not aur_dir.is_dir():
                new = root / "aur.new/os/x86_64"
                failed = build_aur(cfg, new, aur_dir, str(s), f"{m}/$repo/os/$arch", self.log, self.verbose, todo)
                aur_rc = 2 if failed else 0
                shutil.rmtree(root / "aur", ignore_errors=True)
                (root / "aur.new").rename(root / "aur")
                # what each build was made from, to decide next time
                records = {e: records[e] for e in cfg.aur if e in records and e not in todo}
                for e in todo:
                    records[e] = {"source": self.src[e], "failed": e in failed,
                                  "deps": dependencies(built(aur_dir, entry_name(e)[0]), idx)}
                self.state.set("aur_builds", json.dumps(records))
                self.state.commit()
        else:
            shutil.rmtree(root / "aur", ignore_errors=True)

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
            last = self.state.get("resent_from") or self.state.get("last_id", "") or ""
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
            self.state.set("resent_from", None)
            self.state.set("stale", None)
            self.state.commit()
            self.log(f"shipped snapshot {sid} (upstream {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(s))})")
            return aur_rc
        raise UpstreamError(f"{m}: no complete pass after 6 tries")

    def _move(self, m: str, need: list[FileEntry], total: int, chunk: Chunk, dl: Path) -> int:
        """Download need into dl (parallel_downloads at a time) while packing finished files into the
        chunk, so the network doesn't wait for the disk. At most batch_size bytes sit in dl unpacked."""
        failed = done = logged = 0
        budget = threading.Condition()
        held = 0  # bytes downloading or downloaded, not yet packed
        stop = False
        results: queue.Queue = queue.Queue()

        def worker(e: FileEntry) -> None:
            nonlocal held
            with budget:
                budget.wait_for(lambda: stop or held == 0 or held + e.size <= self.cfg.batch_size)
                if stop:
                    return
                held += e.size
            try:
                results.put((e, self.fetch(m, e, dl), None))
            except BaseException as err:  # the packer must hear about it, or it waits forever
                results.put((e, None, err))

        shutil.rmtree(dl, ignore_errors=True)
        progress = Progress(*Progress.get_default_columns()[:-1], DownloadColumn(), TransferSpeedColumn(),
                            console=self.console, disable=not self.verbose, transient=True)
        pool = ThreadPoolExecutor(self.cfg.parallel_downloads)
        try:
            with progress:
                if self.verbose:
                    self._progress, self._task = progress, progress.add_task("download", total=total)
                for e in need:
                    pool.submit(worker, e)
                for _ in need:
                    e, sig, err = results.get()
                    if err:
                        raise err
                    if sig:
                        chunk.add(dl, [e, sig])
                        if self.verbose:
                            self.log(f"  + {e.path}")
                    else:
                        failed += 1
                    for p in (dl / e.path, dl / f"{e.path}.sig"):
                        p.unlink(missing_ok=True)
                    with budget:
                        held -= e.size
                        budget.notify_all()
                    done += e.size
                    if not self.verbose and done - logged >= 2**30:  # the journal gets a line per GiB
                        logged = done
                        self.log(f"[{human(done)} / {human(total)}] chunk at {human(chunk.size)}")
        finally:
            with budget:
                stop = True
                budget.notify_all()
            pool.shutdown(wait=True, cancel_futures=True)
            self._progress = None
            shutil.rmtree(dl, ignore_errors=True)
        return failed
