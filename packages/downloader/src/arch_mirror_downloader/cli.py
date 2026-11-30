"""arch-mirror-downloader: ship consistent Arch repo snapshots (plus AUR builds) as chunks."""

from __future__ import annotations

import fcntl
import tempfile
import time
from pathlib import Path
from typing import Annotated, Optional

import httpx
import typer
from rich.console import Console
from rich.progress import BarColumn, Progress, TextColumn

from .chunk import State
from .config import DEFAULT_CONFIG, default_yaml, load
from .format import parse_db
from .sync import Downloader, client, human

app = typer.Typer(no_args_is_help=True, add_completion=False, help=__doc__)
ConfigOpt = Annotated[Path, typer.Option("--config", "-c", envvar="ARCH_MIRROR_DOWNLOADER_CONFIG",
                                         help="YAML config")]


@app.command()
def sync(config: ConfigOpt = DEFAULT_CONFIG,
         verbose: Annotated[Optional[bool], typer.Option("--verbose/--quiet",
                            help="progress bars and per-file lines (default: when on a terminal)")] = None) -> None:
    """Move what's new upstream out to the outbox as chunks (what the timer runs)."""
    cfg = load(config)
    console = Console(stderr=True)
    cfg.root.mkdir(parents=True, exist_ok=True)
    lock = open(cfg.root / ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        console.print(f"arch-mirror-downloader: another run holds {cfg.root}/.lock")
        raise typer.Exit(1)
    raise typer.Exit(Downloader(cfg, console, console.is_terminal if verbose is None else verbose).sync())


@app.command()
def status(config: ConfigOpt = DEFAULT_CONFIG) -> None:
    """Last snapshot shipped, packages moved, the open chunk."""
    cfg = load(config)
    db = cfg.root / "state.db"
    if not db.exists():
        print("nothing shipped yet")
        return
    st = State(db)
    moved = st.db.execute("SELECT count(*) FROM moved").fetchone()[0]
    pending = st.db.execute("SELECT count(*), coalesce(sum(size), 0) FROM pending").fetchone()
    stamp = st.get("last_stamp")
    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(int(stamp))) if stamp else "-"
    print(f"last shipped: {st.get('last_id', 'none')} (upstream {when}), chunks so far: {st.get('seq', '0')}")
    print(f"packages moved: {moved}; open chunk: {pending[0]} files, {human(pending[1])} of {human(cfg.chunk_limit)}")
    print(f"outbox: {cfg.outbox}")


@app.command()
def rank(urls: Annotated[Optional[list[str]], typer.Argument(help="mirrors to test (default: upstreams)")] = None,
         config: ConfigOpt = DEFAULT_CONFIG) -> None:
    """Which mirrors carry every configured repo, fastest first (about 30 s each)."""
    cfg = load(config)
    console = Console(stderr=True)
    say = lambda msg: console.print(msg, markup=False, highlight=False, soft_wrap=True)  # noqa: E731
    big = "extra-debug" if "extra-debug" in cfg.repos else cfg.repos[0]
    http = client(cfg)
    mirrors = [u.rstrip("/") for u in urls or cfg.upstreams]
    results = []
    for n, m in enumerate(mirrors, 1):
        say(f"[{n}/{len(mirrors)}] {m}/")
        try:
            for r in cfg.repos:
                http.head(f"{m}/{r}/os/x86_64/{r}.db", timeout=60).raise_for_status()
        except httpx.HTTPError:
            say(f"  lacks {r} (or refused), skipped")
            continue
        try:
            with tempfile.NamedTemporaryFile(suffix=".db") as tmp:
                tmp.write(http.get(f"{m}/{big}/os/x86_64/{big}.db", timeout=120).raise_for_status().content)
                tmp.flush()
                largest = max(parse_db(Path(tmp.name), big), key=lambda e: e.size)
            say(f"  has every repo; downloading {largest.path.rsplit('/', 1)[-1]} ({human(largest.size)}) for 25 s")
            # bytes received between second 5 and 25: excludes connection setup and slow start
            got = 0
            with Progress(TextColumn("  {task.description}"), BarColumn(), TextColumn("{task.fields[rate]}"),
                          console=console, transient=True, disable=not console.is_terminal) as bar:
                task = bar.add_task("warming up", total=25, rate="")
                t0 = time.monotonic()
                with http.stream("GET", f"{m}/{largest.path}") as resp:
                    for b in resp.iter_bytes(1 << 16):
                        t = time.monotonic() - t0
                        if t >= 25:
                            break
                        if t >= 5:
                            got += len(b)
                            bar.update(task, description="measuring", rate=f"{got / (t - 5 or 1) / 1e6:.1f} MB/s")
                        bar.update(task, completed=t)
        except httpx.HTTPError as e:
            say(f"  failed: {e}")
            continue
        rate = got / 20 / 1e6
        say(f"  {rate:.1f} MB/s ({rate * 8:.0f} Mbps)")
        results.append((rate, m))
    if results:
        say("fastest first (put them in this order in upstreams):")
    for rate, m in sorted(results, reverse=True):
        print(f"{rate:6.1f} MB/s {rate * 8:5.0f} Mbps  {m}/")


@app.command("default-config")
def default_config() -> None:
    """Print a commented default config (YAML) to stdout."""
    typer.echo(default_yaml())


if __name__ == "__main__":
    app()
