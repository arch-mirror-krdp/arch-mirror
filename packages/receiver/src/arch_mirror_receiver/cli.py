"""arch-mirror-receiver: build a served Arch mirror from the chunks arch-mirror-downloader ships."""

from __future__ import annotations

import fcntl
import signal
import sys
import time
from pathlib import Path
from typing import Annotated

import typer

from .config import DEFAULT_CONFIG, default_yaml, load
from .receiver import Receiver

app = typer.Typer(no_args_is_help=True, add_completion=False, help=__doc__)
ConfigOpt = Annotated[Path, typer.Option("--config", "-c", envvar="ARCH_MIRROR_RECEIVER_CONFIG", help="YAML config")]


def log(msg: str) -> None:
    print(f"arch-mirror-receiver: {msg}", file=sys.stderr, flush=True)


def _open(config: Path) -> Receiver:
    cfg = load(config)
    cfg.root.mkdir(parents=True, exist_ok=True)
    lock = open(cfg.root / ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log(f"another arch-mirror-receiver holds {cfg.root}/.lock")
        raise typer.Exit(1)
    r = Receiver(cfg, log)
    r._lock = lock  # held for the life of the process
    return r


@app.command()
def apply(config: ConfigOpt = DEFAULT_CONFIG) -> None:
    """Apply what's new in the inbox once; publish if a snapshot is complete."""
    _open(config).scan()


@app.command()
def watch(config: ConfigOpt = DEFAULT_CONFIG) -> None:
    """Poll the inbox forever (the service). Polling, not inotify: it works on network shares."""
    r = _open(config)
    stop = False

    def _stop(*_: object) -> None:
        nonlocal stop
        stop = True
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    log(f"watching {r.cfg.inbox} every {r.cfg.poll_interval:g}s; serving {r.cfg.root}/current")
    while not stop:
        try:
            r.scan()
        except OSError as e:  # a share that dropped away comes back
            log(f"scan failed: {e}")
        deadline = time.monotonic() + r.cfg.poll_interval
        while not stop and time.monotonic() < deadline:
            time.sleep(0.5)


@app.command()
def status(config: ConfigOpt = DEFAULT_CONFIG) -> None:
    """Current snapshot, and chunks seen."""
    cfg = load(config)
    r = Receiver(cfg, log)
    print(f"current: {r.current_id()}")
    for name, st, detail in r.db.execute("SELECT name, status, detail FROM chunks ORDER BY name DESC LIMIT 20"):
        print(f"  {st:8} {name}  {detail}")
    if r.meta("final"):
        print("a complete snapshot is waiting for missing files (see the log)")


@app.command("default-config")
def default_config() -> None:
    """Print a commented default config (YAML) to stdout."""
    typer.echo(default_yaml())


if __name__ == "__main__":
    app()
