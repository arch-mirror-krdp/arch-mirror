"""arch-mirror-downloader: ship consistent Arch repo snapshots (plus AUR builds) as chunks."""

from __future__ import annotations

import fcntl
import sys
import tempfile
import time
from pathlib import Path
from typing import Annotated, Optional

import httpx
import typer
from rich.console import Console
from rich.progress import BarColumn, Progress, TextColumn

from .chunk import State, resend as resend_chunk, reset as reset_state
from .config import DEFAULT_CONFIG, Config, default_yaml, load
from .format import parse_db
from .sync import Downloader, human

app = typer.Typer(no_args_is_help=True, help=__doc__)
ConfigOpt = Annotated[Path, typer.Option("--config", "-c", envvar="ARCH_MIRROR_DOWNLOADER_CONFIG",
                                         help="YAML config")]


def _lock(cfg: Config):
    cfg.root.mkdir(parents=True, exist_ok=True)
    lock = open(cfg.root / ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print(f"arch-mirror-downloader: another run holds {cfg.root}/.lock", file=sys.stderr)
        raise typer.Exit(1)
    return lock


@app.command()
def sync(config: ConfigOpt = DEFAULT_CONFIG,
         verbose: Annotated[Optional[bool], typer.Option("--verbose/--quiet",
                            help="progress bars and per-file lines (default: when on a terminal)")] = None) -> None:
    """Move what's new upstream out to the outbox as chunks (what the timer runs)."""
    cfg = load(config)
    console = Console(stderr=True)
    lock = _lock(cfg)  # noqa: F841  held until exit
    raise typer.Exit(Downloader(cfg, console, console.is_terminal if verbose is None else verbose).sync())


@app.command()
def reset(config: ConfigOpt = DEFAULT_CONFIG,
          aur: Annotated[bool, typer.Option("--aur", help="also drop the AUR builds (all rebuilt next sync)")] = False,
          yes: Annotated[bool, typer.Option("--yes", "-y", help="don't ask")] = False) -> None:
    """Forget what was shipped: the next sync downloads and ships everything again (base full).
    For a lost chunk, or to test. Chunks already in the outbox are left alone."""
    cfg = load(config)
    lock = _lock(cfg)  # noqa: F841
    if not yes:
        typer.confirm(f"Forget everything shipped from {cfg.root}? The next sync sends the whole mirror again",
                      abort=True)
    reset_state(cfg, State(cfg.root / "state.db"), aur)
    print(f"reset: the next sync sends everything again{' and rebuilds every AUR package' if aur else ''}")


@app.command()
def resend(chunk: Annotated[str, typer.Argument(help="file name of the lost chunk, as it was in the outbox")],
           config: ConfigOpt = DEFAULT_CONFIG) -> None:
    """A chunk never reached the receiver: the next sync ships a base full snapshot with its packages
    (in their versions upstream now), the rest of its snapshot and all shipped since."""
    cfg = load(config)
    lock = _lock(cfg)  # noqa: F841
    try:
        forgot = resend_chunk(cfg, State(cfg.root / "state.db"), Path(chunk).name)
    except ValueError as e:
        print(f"arch-mirror-downloader: {e}", file=sys.stderr)
        raise typer.Exit(1)
    print(f"resend: the next sync sends again what {', '.join(forgot)} carried")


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
    # the test file: big enough to outlast the measurement on a fast link
    big = next((r for r in ("extra-debug", "extra") if r in cfg.repos), cfg.repos[0])
    # short timeouts: a dead mirror should fail in seconds, not hang the whole ranking
    http = httpx.Client(headers={"User-Agent": cfg.user_agent}, follow_redirects=True,
                        timeout=httpx.Timeout(10), transport=httpx.HTTPTransport(retries=1))
    mirrors = [u.rstrip("/") for u in urls or cfg.upstreams]
    results: list[tuple[float, str]] = []
    failed: list[tuple[str, str]] = []

    def why(e: httpx.HTTPError) -> str:  # some httpx errors have an empty message
        if isinstance(e, httpx.HTTPStatusError):
            return f"HTTP {e.response.status_code}"
        if isinstance(e, httpx.ReadTimeout):
            return "stalled: no data for 10 s"
        if isinstance(e, httpx.ConnectTimeout):
            return "no answer within 10 s (connect timeout)"
        return f"{type(e).__name__}: {e}" if str(e) else type(e).__name__

    def fail(m: str, reason: str) -> None:
        say(f"  FAILED: {reason}")
        failed.append((m, reason))
    for n, m in enumerate(mirrors, 1):
        say(f"[{n}/{len(mirrors)}] {m}/")
        say(f"  checking {', '.join(cfg.repos)}")
        try:
            for r in cfg.repos:
                http.head(f"{m}/{r}/os/x86_64/{r}.db").raise_for_status()
        except httpx.HTTPError as e:
            fail(m, f"{r}/os/x86_64/{r}.db: {why(e)}")
            continue
        try:
            with tempfile.NamedTemporaryFile(suffix=".db") as tmp:
                tmp.write(http.get(f"{m}/{big}/os/x86_64/{big}.db", timeout=httpx.Timeout(10, read=60)).raise_for_status().content)
                tmp.flush()
                largest = max(parse_db(Path(tmp.name), big), key=lambda e: e.size)
            say(f"  has every repo; downloading {largest.path.rsplit('/', 1)[-1]} ({human(largest.size)}) for 25 s")
            # steady rate: from second 5 to 25, leaving out connection setup and slow start; a file
            # that finishes sooner is measured from 30% of its transfer time
            samples = [(0.0, 0)]
            with Progress(TextColumn("  {task.description}"), BarColumn(), TextColumn("{task.fields[rate]}"),
                          console=console, transient=True, disable=not console.is_terminal) as bar:
                task = bar.add_task("measuring", total=25, rate="")
                t0 = time.monotonic()
                with http.stream("GET", f"{m}/{largest.path}") as resp:
                    resp.raise_for_status()
                    for b in resp.iter_bytes(1 << 16):
                        t = time.monotonic() - t0
                        samples.append((t, samples[-1][1] + len(b)))
                        bar.update(task, completed=t, rate=f"{samples[-1][1] / t / 1e6:.1f} MB/s")
                        if t >= 25:
                            break
        except httpx.HTTPError as e:
            fail(m, why(e))
            continue
        end_t, end_b = samples[-1]
        warm_t, warm_b = next(x for x in samples if x[0] >= min(5.0, end_t * 0.3))
        if end_b == 0 or end_t <= warm_t:
            fail(m, f"no usable data ({human(end_b)} in {end_t:.1f} s)")
            continue
        rate = (end_b - warm_b) / (end_t - warm_t) / 1e6
        if end_t < 25:
            say(f"  (all {human(end_b)} in {end_t:.1f} s)")
        say(f"  {rate:.1f} MB/s ({rate * 8:.0f} Mbps)")
        results.append((rate, m))
    if results:
        say("fastest first (put them in this order in upstreams):")
    for rate, m in sorted(results, reverse=True):
        print(f"{rate:6.1f} MB/s {rate * 8:5.0f} Mbps  {m}/")
    for m, reason in failed:
        print(f"  FAILED ({reason})  {m}/")


@app.command("default-config")
def default_config() -> None:
    """Print a commented default config (YAML) to stdout."""
    typer.echo(default_yaml())


if __name__ == "__main__":
    app()
