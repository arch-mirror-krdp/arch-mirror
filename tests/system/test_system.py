"""End-to-end, local and manual: real core from the internet, through a one-way hop, into a served repo.

    uv run pytest -m system -s

  downloader container -> write dir -> mover container -> read dir (mounted read-only) -> receiver
  container -> output dir -> pacman in an Arch container installs from it (file://).

Downloads core (~2 GB) on every run, in 100M chunks, and builds pfetch (AUR, no dependencies).
Needs docker (the downloader's AUR builds use the host's docker socket). Work dirs go under
$ARCH_MIRROR_TEST_DIR (default: the system temp dir); ARCH_MIRROR_TEST_KEEP=1 keeps them.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.system

REPO = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
MAGIC, SUFFIX, LIMIT = "SYS1", ".chunk", 100 * 2**20
UPSTREAM = os.environ.get("ARCH_MIRROR_TEST_UPSTREAM", "https://at.arch.mirror.kescher.at/")
TAG = uuid.uuid4().hex[:8]


def docker(*args: str, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], check=True, text=True, **kw)


@pytest.fixture(scope="module")
def images() -> dict[str, str]:
    out = {}
    for p in ("downloader", "receiver"):
        out[p] = f"arch-mirror-test-{p}:latest"
        docker("build", "-q", "-t", out[p], "-f", str(HERE / f"Dockerfile.{p}"), str(REPO / "packages" / p),
               stdout=subprocess.DEVNULL)
    return out


@pytest.fixture
def work():
    # same path inside the containers as on the host: the downloader's AUR builds mount it via the host daemon
    base = Path(tempfile.mkdtemp(prefix="arch-mirror-system-", dir=os.environ.get("ARCH_MIRROR_TEST_DIR")))
    dirs = {k: base / k for k in ("state", "write", "read", "out", "conf")}
    for d in dirs.values():
        d.mkdir()
    yield dirs
    if not os.environ.get("ARCH_MIRROR_TEST_KEEP"):
        shutil.rmtree(base, ignore_errors=True)


def test_core_through_a_one_way_hop(images, work):
    w = {k: str(v) for k, v in work.items()}
    (work["conf"] / "downloader.yaml").write_text(yaml.safe_dump({
        "root": w["state"], "outbox": w["write"], "upstreams": [UPSTREAM], "repos": ["core"],
        "chunk_limit": "100M", "chunk_magic": MAGIC, "chunk_suffix": SUFFIX, "aur": ["pfetch"]}))
    (work["conf"] / "receiver.yaml").write_text(yaml.safe_dump({
        "inbox": w["read"], "root": w["out"], "chunk_magic": MAGIC, "chunk_suffix": SUFFIX,
        "poll_interval": 2, "settle_seconds": 3, "title": "System test mirror"}))
    run = ["run", "--security-opt", "label=disable", "--user", f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/tmp"]
    vol = lambda k, mode="rw": ["-v", f"{w[k]}:{w[k]}:{mode}"]  # noqa: E731
    mover, receiver = f"arch-mirror-test-mover-{TAG}", f"arch-mirror-test-receiver-{TAG}"
    sock = "/var/run/docker.sock"

    docker(*run, "-d", "--name", mover, *vol("write"), *vol("read"), "-v", f"{HERE / 'mover.py'}:/mover.py:ro",
           "docker.io/library/python:3.13-slim", "python", "/mover.py", w["write"], w["read"], SUFFIX,
           stdout=subprocess.DEVNULL)
    docker(*run, "-d", "--name", receiver, *vol("read", "ro"), *vol("out"), *vol("conf", "ro"),
           images["receiver"], "watch", "-c", f"{w['conf']}/receiver.yaml", stdout=subprocess.DEVNULL)

    def sync() -> subprocess.CompletedProcess:
        return subprocess.run(["docker", *run, "--rm", "--group-add", str(os.stat(sock).st_gid), "-v", f"{sock}:{sock}",
                               *vol("state"), *vol("write"), *vol("conf", "ro"), images["downloader"],
                               "sync", "--quiet", "-c", f"{w['conf']}/downloader.yaml"],
                              text=True, capture_output=True, timeout=3600)

    try:
        r = sync()
        print(r.stderr[-4000:])
        assert r.returncode == 0, r.stderr[-2000:]
        sid = sqlite3.connect(work["state"] / "state.db").execute(
            "SELECT value FROM meta WHERE key = 'last_id'").fetchone()[0]

        # the receiver publishes once every chunk has come across
        snap_file = work["out"] / "current/snapshot.json"
        deadline = time.time() + 900
        while not (snap_file.is_file() and json.loads(snap_file.read_text())["id"] == sid):
            assert time.time() < deadline, f"receiver never published {sid}"
            assert docker("inspect", "-f", "{{.State.Running}}", receiver, capture_output=True).stdout.strip() == "true"
            time.sleep(2)
        snap = json.loads(snap_file.read_text())

        # chunks: magic, suffix, size limit (a single package bigger than the limit may go alone)
        chunks = sorted(work["read"].iterdir())
        assert not list(work["write"].iterdir()), "mover left chunks behind"
        assert len(chunks) >= 15 and all(c.name.endswith(SUFFIX) for c in chunks)
        for c in chunks:
            with open(c, "rb") as f:
                assert f.read(4) == MAGIC.encode(), c
            assert c.stat().st_size <= LIMIT + 2 * 2**20 or len(json.loads(
                (work["out"] / "messages" / f"{c.name}.json").read_text())["files"]) <= 2, c

        # the served repo and its page
        assert {r["name"] for r in snap["repos"]} == {"core", "aur"}
        assert [p["name"] for p in snap["aur"]] == ["pfetch"]
        page = (work["out"] / "current/index.html").read_text()
        assert sid in page and "pfetch" in page and (work["out"] / "current/style.css").is_file()

        # a real pacman installs from it, signatures checked
        conf = ("[options]\nArchitecture = auto\nSigLevel = Required DatabaseOptional\n"
                "[core]\nServer = file:///mirror/current/$repo/os/$arch\n"
                "[aur]\nSigLevel = Optional TrustAll\nServer = file:///mirror/current/$repo/os/$arch\n")
        docker("run", "--rm", "--security-opt", "label=disable", "-v", f"{w['out']}:/mirror:ro",
               "docker.io/archlinux/archlinux:base", "bash", "-euc",
               f"printf '{conf}' > /etc/pacman.conf; pacman-key --init >/dev/null 2>&1; "
               "pacman-key --populate archlinux >/dev/null 2>&1; pacman -Sy --noconfirm archlinux-keyring >/dev/null; "
               "pacman -S --noconfirm pfetch nano >/dev/null; pfetch >/dev/null; nano --version | head -1")

        # nothing new (or a small update if upstream moved meanwhile): either way a clean run
        r = sync()
        assert r.returncode == 0, r.stderr[-2000:]
        assert "already at upstream state" in r.stderr or "shipped snapshot" in r.stderr
    finally:
        logs = subprocess.run(["docker", "logs", receiver], capture_output=True, text=True)
        print("--- receiver log ---\n" + (logs.stdout + logs.stderr)[-4000:])
        subprocess.run(["docker", "rm", "-f", mover, receiver], capture_output=True)
