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
from arch_mirror_receiver.format import parse_db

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


class Hop:
    """downloader -> mover (optionally dropping one chunk) -> receiver, on the work dirs."""

    def __init__(self, images: dict[str, str], work: dict[str, Path], aur: list[str], drop: int = 0):
        self.images, self.work = images, work
        self.w = w = {k: str(v) for k, v in work.items()}
        (work["conf"] / "downloader.yaml").write_text(yaml.safe_dump({
            "root": w["state"], "outbox": w["write"], "upstreams": [UPSTREAM], "repos": ["core"],
            "chunk_limit": "100M", "chunk_magic": MAGIC, "chunk_suffix": SUFFIX, "aur": aur}))
        (work["conf"] / "receiver.yaml").write_text(yaml.safe_dump({
            "inbox": w["read"], "root": w["out"], "chunk_magic": MAGIC, "chunk_suffix": SUFFIX,
            "poll_interval": 2, "settle_seconds": 3, "title": "System test mirror"}))
        self.run = ["run", "--security-opt", "label=disable", "--user", f"{os.getuid()}:{os.getgid()}", "-e", "HOME=/tmp"]
        self.mover, self.receiver = f"arch-mirror-test-mover-{TAG}", f"arch-mirror-test-receiver-{TAG}"
        docker(*self.run, "-d", "--name", self.mover, *self.vol("write"), *self.vol("read"),
               "-v", f"{HERE / 'mover.py'}:/mover.py:ro", "docker.io/library/python:3.14-slim",
               "python", "/mover.py", w["write"], w["read"], SUFFIX, str(drop), stdout=subprocess.DEVNULL)
        docker(*self.run, "-d", "--name", self.receiver, *self.vol("read", "ro"), *self.vol("out"),
               *self.vol("conf", "ro"), images["receiver"], "watch", "-c", f"{w['conf']}/receiver.yaml",
               stdout=subprocess.DEVNULL)

    def vol(self, k: str, mode: str = "rw") -> list[str]:
        return ["-v", f"{self.w[k]}:{self.w[k]}:{mode}"]

    def downloader(self, *args: str) -> subprocess.CompletedProcess:
        sock = "/var/run/docker.sock"
        return subprocess.run(["docker", *self.run, "--rm", "--group-add", str(os.stat(sock).st_gid),
                               "-v", f"{sock}:{sock}", *self.vol("state"), *self.vol("write"), *self.vol("conf", "ro"),
                               self.images["downloader"], *args, "-c", f"{self.w['conf']}/downloader.yaml"],
                              text=True, capture_output=True, timeout=3600)

    def sync(self) -> str:
        """One sync that must ship or find nothing new; the snapshot id it leaves as last shipped."""
        r = self.downloader("sync", "--quiet")
        print(r.stderr[-4000:])
        assert r.returncode == 0, r.stderr[-2000:]
        return sqlite3.connect(self.work["state"] / "state.db").execute(
            "SELECT value FROM meta WHERE key = 'last_id'").fetchone()[0]

    def alive(self) -> None:
        assert docker("inspect", "-f", "{{.State.Running}}", self.receiver,
                      capture_output=True).stdout.strip() == "true"

    def published(self, sid: str) -> dict:
        """Wait for the receiver to publish sid; its snapshot.json."""
        snap_file = self.work["out"] / "current/snapshot.json"
        deadline = time.time() + 900
        while not (snap_file.is_file() and json.loads(snap_file.read_text())["id"] == sid):
            assert time.time() < deadline, f"receiver never published {sid}"
            self.alive()
            time.sleep(2)
        return json.loads(snap_file.read_text())

    def all_taken(self) -> None:
        """Wait until the mover is done and the receiver has looked at every chunk that came across."""
        deadline = time.time() + 900
        while True:
            arrived = {c.name for c in self.work["read"].iterdir()}
            seen = dict(sqlite3.connect(f"file:{self.work['out']}/receiver.db?mode=ro", uri=True).execute(
                "SELECT name, status FROM chunks")) if (self.work["out"] / "receiver.db").exists() else {}
            if not list(self.work["write"].iterdir()) and arrived and arrived <= set(seen):
                assert all(v == "ok" for v in seen.values()), seen
                return
            assert time.time() < deadline, "receiver never took every chunk"
            self.alive()
            time.sleep(2)

    def pacman(self, script: str, conf: str) -> None:
        """A real pacman in an Arch container, the mirror at /mirror, signatures checked."""
        docker("run", "--rm", "--security-opt", "label=disable", "-v", f"{self.w['out']}:/mirror:ro",
               "docker.io/archlinux/archlinux:base", "bash", "-euc",
               f"printf '{conf}' > /etc/pacman.conf; pacman-key --init >/dev/null 2>&1; "
               "pacman-key --populate archlinux >/dev/null 2>&1; pacman -Sy --noconfirm archlinux-keyring >/dev/null; "
               + script)

    def close(self) -> None:
        for c in (self.mover, self.receiver):
            logs = subprocess.run(["docker", "logs", c], capture_output=True, text=True)
            print(f"--- {c} log ---\n" + (logs.stdout + logs.stderr)[-4000:])
        subprocess.run(["docker", "rm", "-f", self.mover, self.receiver], capture_output=True)


CORE = ("[options]\nArchitecture = auto\nSigLevel = Required DatabaseOptional\n"
        "[core]\nServer = file:///mirror/current/$repo/os/$arch\n")


@pytest.fixture
def hop(images, work, request):
    h = Hop(images, work, **getattr(request, "param", {}))
    yield h
    h.close()


@pytest.mark.parametrize("hop", [{"aur": ["pfetch"]}], indirect=True)
def test_core_through_a_one_way_hop(hop):
    work = hop.work
    sid = hop.sync()
    snap = hop.published(sid)  # once every chunk has come across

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

    hop.pacman("pacman -S --noconfirm pfetch nano >/dev/null; pfetch >/dev/null; nano --version | head -1",
               CORE + "[aur]\nSigLevel = Optional TrustAll\nServer = file:///mirror/current/$repo/os/$arch\n")

    # nothing new (or a small update if upstream moved meanwhile): either way a clean run
    r = hop.downloader("sync", "--quiet")
    assert r.returncode == 0, r.stderr[-2000:]
    assert "already at upstream state" in r.stderr or "shipped snapshot" in r.stderr


@pytest.mark.parametrize("hop", [{"aur": [], "drop": 3}], indirect=True)
def test_resend_a_lost_chunk(hop):
    """The link loses a chunk of the first snapshot: nothing is published; after `resend` the next
    sync's snapshot gets through, the lost packages with it."""
    work = hop.work
    first = hop.sync()
    hop.all_taken()
    shipped = {p.name.removesuffix(".json") for p in (work["state"] / "messages").iterdir()}
    lost = shipped - {c.name for c in work["read"].iterdir()}
    assert len(lost) == 1, lost
    lost_name = lost.pop()
    assert not (work["out"] / "current").exists(), "published without the lost chunk"
    lost_pkgs = [f["name"] for f in json.loads((work["state"] / "messages" / f"{lost_name}.json").read_text())["files"]
                 if f["name"]]
    assert lost_pkgs

    r = hop.downloader("resend", lost_name)
    assert r.returncode == 0, r.stderr
    print(r.stdout)
    sid = hop.sync()
    assert sid != first
    hop.published(sid)
    # every package of the lost chunk is served (in whatever version upstream has now), and pacman
    # fetches them from the mirror, checking signatures and checksums
    cur = work["out"] / "current"
    served = {e.name: e for e in parse_db(cur / "core/os/x86_64/core.db", "core")}
    gone = [n for n in lost_pkgs if n not in served]  # dropped from core upstream meanwhile
    assert len(gone) < len(lost_pkgs), gone
    for n in lost_pkgs:
        if n in served:
            assert (cur / served[n].path).is_file() and (cur / f"{served[n].path}.sig").is_file(), n
    hop.pacman(f"pacman -Swdd --noconfirm {' '.join(n for n in lost_pkgs if n in served)} >/dev/null; "
               "echo lost packages fetched and verified", CORE)
