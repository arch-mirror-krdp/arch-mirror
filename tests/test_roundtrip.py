"""Fast tests: downloader sync against a fake mirror on localhost -> chunks -> receiver -> served repo."""

from __future__ import annotations

import functools
import json
import hashlib
import io
import os
import random
import tarfile
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from rich.console import Console

from arch_mirror_downloader import format as dfmt
from arch_mirror_downloader.chunk import Chunk, State
from arch_mirror_downloader.config import Config as DConfig, parse_size
from arch_mirror_downloader.sync import Downloader
from arch_mirror_receiver import format as rfmt
from arch_mirror_receiver.config import Config as RConfig
from arch_mirror_receiver.receiver import Receiver


class Mirror:
    def __init__(self, root: Path):
        self.root = root
        self.pkgs: dict[str, dict[str, tuple[str, int]]] = {"core": {}, "extra": {}}  # repo -> name -> (version, kb)

    def pkg(self, repo: str, name: str, version: str, kb: int = 60) -> None:
        d = self.root / repo / "os/x86_64"
        d.mkdir(parents=True, exist_ok=True)
        for old in d.glob(f"{name}-*"):
            old.unlink()
        f = d / f"{name}-{version}-x86_64.pkg.tar.zst"
        f.write_bytes(random.randbytes(kb * 1024))
        (d / f"{f.name}.sig").write_bytes(b"sig")
        self.pkgs.setdefault(repo, {})[name] = (version, kb)

    def publish(self, stamp: int) -> None:
        for repo, pkgs in self.pkgs.items():
            (self.root / repo / "os/x86_64").mkdir(parents=True, exist_ok=True)
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as t:
                for name, (version, _) in pkgs.items():
                    f = self.root / repo / "os/x86_64" / f"{name}-{version}-x86_64.pkg.tar.zst"
                    desc = (f"%FILENAME%\n{f.name}\n\n%NAME%\n{name}\n\n%VERSION%\n{version}\n\n"
                            f"%CSIZE%\n{f.stat().st_size}\n\n%SHA256SUM%\n{hashlib.sha256(f.read_bytes()).hexdigest()}\n")
                    ti = tarfile.TarInfo(f"{name}-{version}/desc")
                    ti.size = len(desc)
                    t.addfile(ti, io.BytesIO(desc.encode()))
            for ext in ("db", "files"):
                (self.root / repo / "os/x86_64" / f"{repo}.{ext}").write_bytes(buf.getvalue())
        (self.root / "lastupdate").write_text(f"{stamp}\n")


@pytest.fixture
def env(tmp_path: Path):
    mirror = Mirror(tmp_path / "mirror")
    class Quiet(SimpleHTTPRequestHandler):
        def log_message(self, *a: object) -> None:
            pass
    handler = functools.partial(Quiet, directory=str(mirror.root))
    mirror.root.mkdir()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    d = DConfig(root=tmp_path / "send" / "deeper", outbox=tmp_path / "out" / "not" / "yet", upstreams=[f"http://127.0.0.1:{srv.server_port}"],
                repos=["core", "extra"], chunk_limit="200K", chunk_magic="TST1", chunk_suffix=".blob")
    r = RConfig(inbox=d.outbox, root=tmp_path / "recv" / "deeper", chunk_magic="TST1", chunk_suffix=".blob",
                settle_seconds=0, title="Test mirror")
    yield mirror, d, r
    srv.shutdown()


def send(cfg: DConfig) -> int:
    return Downloader(cfg, Console(stderr=True), verbose=False).sync()


def recv(cfg: RConfig) -> Receiver:
    r = Receiver(cfg, print)
    r.scan()
    return r


def test_format_copies_identical():
    assert Path(dfmt.__file__).read_text() == Path(rfmt.__file__).read_text()


@pytest.mark.parametrize("cli", ["downloader", "receiver"])
def test_default_config_loads(cli, tmp_path):
    import importlib
    from typer.testing import CliRunner
    mod = importlib.import_module(f"arch_mirror_{cli}")
    out = CliRunner().invoke(importlib.import_module(f"{mod.__name__}.cli").app, ["default-config"])
    assert out.exit_code == 0 and out.stdout.startswith(f"# arch-mirror-{cli} config")
    (tmp_path / "c.yaml").write_text(out.stdout)
    cfg = importlib.import_module(f"{mod.__name__}.config")
    assert cfg.load(tmp_path / "c.yaml") == cfg.Config.model_validate(
        {"outbox": "/mnt/oneway"} if cli == "downloader" else {"inbox": "/mnt/inbox"})


def test_parse_size():
    assert parse_size("100M") == 100 * 2**20 and parse_size("1.5G") == int(1.5 * 2**30) and parse_size(7) == 7
    with pytest.raises(ValueError):
        parse_size("lots")


def test_ship_apply_update(env):
    mirror, dcfg, rcfg = env
    for i in range(6):
        mirror.pkg("core", f"c{i}", "1.0-1")
        mirror.pkg("extra", f"e{i}", "2.0-1")
    mirror.publish(1000)

    assert send(dcfg) == 0
    chunks = sorted(dcfg.outbox.iterdir())
    assert len(chunks) >= 3 and all(c.suffix == ".blob" for c in chunks)
    assert all(c.read_bytes()[:4] == b"TST1" for c in chunks)
    assert all(c.stat().st_size < 200 * 1024 + 70 * 1024 for c in chunks)  # limit + at most one package
    assert send(dcfg) == 0 and len(list(dcfg.outbox.iterdir())) == len(chunks)  # nothing new

    r = recv(rcfg)
    assert r.current_id() == "1000"
    cur = rcfg.root / "current"
    assert (cur / "core/os/x86_64/c1-1.0-1-x86_64.pkg.tar.zst.sig").is_file()
    assert "Test mirror" in (cur / "index.html").read_text() and (cur / "style.css").is_file()

    # one new version: only it travels
    mirror.pkg("core", "c2", "1.1-1")
    mirror.publish(1001)
    before = set(dcfg.outbox.iterdir())
    assert send(dcfg) == 0
    new = sorted(set(dcfg.outbox.iterdir()) - before)
    with open(new[-1], "rb") as f:
        f.read(4)
        names = tarfile.open(fileobj=f, mode="r|").getnames()
    assert [n for n in names if n.endswith(".pkg.tar.zst")] == ["core/os/x86_64/c2-1.1-1-x86_64.pkg.tar.zst"]
    r = recv(rcfg)
    assert r.current_id() == "1001"
    assert (cur / "core/os/x86_64/c2-1.1-1-x86_64.pkg.tar.zst").is_file()
    assert not (cur / "core/os/x86_64/c2-1.0-1-x86_64.pkg.tar.zst").exists()
    assert "1.1-1" in (cur / "index.html").read_text()  # in the changes table


def test_bad_chunks_rejected(env, tmp_path):
    mirror, dcfg, rcfg = env
    mirror.pkg("core", "c0", "1.0-1")
    mirror.publish(1000)
    assert send(dcfg) == 0
    good = sorted(dcfg.outbox.iterdir())[0]
    data = bytearray(good.read_bytes())
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    data[len(data) // 3] ^= 0xFF
    (inbox / "a.blob").write_bytes(data)
    (inbox / "b.blob").write_bytes(b"NOPE" + bytes(data[4:]))
    (inbox / "c.blob").write_bytes(good.read_bytes()[: len(data) // 2])  # truncated
    r = recv(rcfg.model_copy(update={"inbox": inbox}))
    rows = dict(r.db.execute("SELECT name, status FROM chunks"))
    assert rows == {"a.blob": "bad", "b.blob": "bad", "c.blob": "bad"}
    assert r.current_id() == "none"


def test_out_of_order_and_waiting(env):
    mirror, dcfg, rcfg = env
    for i in range(6):
        mirror.pkg("core", f"c{i}", "1.0-1")
    mirror.publish(1000)
    assert send(dcfg) == 0
    first = sorted(dcfg.outbox.iterdir())
    mirror.pkg("core", "c3", "1.1-1")
    mirror.publish(1001)
    assert send(dcfg) == 0
    second = sorted(set(dcfg.outbox.iterdir()) - set(first))
    hold = dcfg.outbox.parent / "hold"
    hold.mkdir()
    for f in first[:2]:
        f.rename(hold / f.name)
    r = recv(rcfg)  # the second snapshot's chunk waits for its base; the first lacks two chunks
    assert r.current_id() == "none"
    status = dict(r.db.execute("SELECT name, status FROM chunks"))
    assert status[second[0].name] == "waiting"
    for f in hold.iterdir():
        f.rename(dcfg.outbox / f.name)
    r.scan()
    assert r.current_id() == "1000"
    r.scan()  # now its base is here
    assert r.current_id() == "1001"


def test_interrupted_chunk_resumes(env):
    mirror, dcfg, rcfg = env
    dcfg.root.mkdir(parents=True)
    st = State(dcfg.root / "state.db")
    c = Chunk(dcfg.model_copy(update={"chunk_limit": 10**9}), st, print)
    src = dcfg.root / "x"
    (src / "core").mkdir(parents=True)
    (src / "core/a").write_bytes(b"a" * 1000)
    c.add(src, [dfmt.FileEntry(path="core/a", sha256="0" * 64, size=1000)])
    size = c.size
    with open(c.path, "ab") as f:
        f.write(b"half a file")  # killed mid-append
    c2 = Chunk(dcfg, State(dcfg.root / "state.db"), print)
    assert c2.size == size and not c2.empty()


def test_failed_move_reuses_the_number(env, monkeypatch):
    """A chunk that never reached the outbox leaves no gap, no half copy and no stale message."""
    mirror, dcfg, rcfg = env
    for i in range(6):
        mirror.pkg("core", f"c{i}", "1.0-1")
    mirror.publish(1000)
    import arch_mirror_downloader.chunk as chunk_mod
    real_move = chunk_mod.shutil.move

    def half_move(src, dst):  # killed mid-copy: a partial .part, the source still there
        Path(dst).parent.mkdir(parents=True, exist_ok=True)
        Path(dst).write_bytes(Path(src).read_bytes()[:100])
        raise KeyboardInterrupt
    monkeypatch.setattr(chunk_mod.shutil, "move", half_move)
    with pytest.raises(KeyboardInterrupt):
        send(dcfg)
    monkeypatch.setattr(chunk_mod.shutil, "move", real_move)
    assert send(dcfg) == 0
    names = sorted(p.name for p in dcfg.outbox.iterdir())
    assert [n[-11:] for n in names] == [f"{i:06d}.blob" for i in range(1, len(names) + 1)], names  # no gap, no .part
    assert sorted(p.name for p in (dcfg.root / "messages").iterdir()) == [f"{n}.json" for n in names]
    assert recv(rcfg).current_id() == "1000"


def _fake_build(aur: Path, name: str, version: str, depends: list[str]) -> None:
    """A package file with a real .PKGINFO, and the .<name>.files list a build leaves."""
    aur.mkdir(parents=True, exist_ok=True)
    info = f"pkgname = {name}\npkgver = {version}\n" + "".join(f"depend = {d}\n" for d in depends)
    f = f"{name}-{version}-x86_64.pkg.tar.zst"
    with tarfile.open(aur / f, "w:zst") as t:
        ti = tarfile.TarInfo(".PKGINFO")
        ti.size = len(info)
        t.addfile(ti, io.BytesIO(info.encode()))
    (aur / f".{name}.files").write_text(f + "\n")


def test_aur_rebuild_plan(tmp_path):
    from arch_mirror_downloader.aur import dependencies, built, plan
    cfg = DConfig(outbox=tmp_path, repos=["core", "extra"], aur=["tool", "plugin", {"local": "mine"}])
    aur = tmp_path / "aur"
    _fake_build(aur, "tool", "1-1", ["glibc>=2.40", "libfoo.so=1-64"])
    _fake_build(aur, "plugin", "1-1", ["tool"])
    _fake_build(aur, "mine", "1-1", ["bash"])
    idx = {"glibc": "glibc 2.42-1", "libfoo.so": "libfoo 1.0-1", "bash": "bash 5.3-1"}
    src = {"tool": "1-1", "plugin": "1-1", "local:mine": "abc"}
    rec = {e: {"source": src[e], "failed": False, "deps": dependencies(built(aur, e.split(":")[-1]), idx)}
           for e in cfg.aur}
    assert rec["tool"]["deps"] == {"glibc": "glibc 2.42-1", "libfoo.so": "libfoo 1.0-1"}
    log: list[str] = []
    assert plan(cfg, src, rec, aur, idx, log.append) == set()  # nothing changed: a restart builds nothing
    # a library update rebuilds what uses it, and what depends on that
    assert plan(cfg, src, rec, aur, {**idx, "libfoo.so": "libfoo 2.0-1"}, log.append) == {"tool", "plugin"}
    assert any("libfoo.so: libfoo 1.0-1 -> libfoo 2.0-1" in line for line in log)
    # an edited local dir; a failed last build; a new AUR version
    assert plan(cfg, {**src, "local:mine": "def"}, rec, aur, idx, log.append) == {"local:mine"}
    assert plan(cfg, src, {**rec, "plugin": {**rec["plugin"], "failed": True}}, aur, idx, log.append) == {"plugin"}
    assert plan(cfg, {**src, "tool": "1-2"}, rec, aur, idx, log.append) == {"tool", "plugin"}
    # an unreachable AUR doesn't rebuild everything
    assert plan(cfg, {**src, "tool": "unknown"}, rec, aur, idx, log.append) == set()
    assert plan(cfg.model_copy(update={"aur_rebuild": "always"}), src, rec, aur, idx, log.append) == set(cfg.aur)


def test_chunk_names_and_reset(env):
    """Names carry the time, so even a fresh state db (seq back to 1) never reuses one; reset resends
    everything."""
    import re
    from arch_mirror_downloader.chunk import reset
    mirror, dcfg, rcfg = env
    for i in range(3):
        mirror.pkg("core", f"c{i}", "1.0-1")
    mirror.publish(1000)
    assert send(dcfg) == 0
    first = sorted(p.name for p in dcfg.outbox.iterdir())
    assert all(re.fullmatch(r"am-\d{8}-\d{6}-\d{6}\.blob", n) for n in first), first
    assert recv(rcfg).current_id() == "1000"
    reset(dcfg, State(dcfg.root / "state.db"), aur=False)
    assert send(dcfg) == 0
    second = sorted(set(p.name for p in dcfg.outbox.iterdir()) - set(first))
    assert len(second) == len(first) and second > first  # all of it again, new names, sorting after
    r = recv(rcfg)  # base full: the receiver takes the resend; the repeat id 1000 becomes 1000r2
    assert r.current_id() == "1000r2"
    assert (rcfg.root / "snapshots/1000").is_dir()  # the published one was not replaced


def test_resend_lost_chunk(env):
    """A lost chunk's snapshot and all shipped since go again (as upstream has them now) as a base full
    snapshot, which the receiver takes whatever it has, even if the chunk wasn't lost after all."""
    from arch_mirror_downloader.chunk import resend
    mirror, dcfg, rcfg = env
    for i in range(6):
        mirror.pkg("core", f"c{i}", "1.0-1")
    mirror.publish(1000)
    assert send(dcfg) == 0
    first = sorted(dcfg.outbox.iterdir())
    mirror.pkg("core", "c5", "1.1-1")
    mirror.publish(1001)
    assert send(dcfg) == 0
    second = sorted(set(dcfg.outbox.iterdir()) - set(first))
    lost = first[1]
    lost_pkgs = [f["name"] for f in json.loads((dcfg.root / "messages" / f"{lost.name}.json").read_text())["files"]
                 if f["name"]]
    lost.unlink()
    assert recv(rcfg).current_id() == "none"  # 1000 lacks files, 1001's chunk waits for 1000

    mirror.pkg("core", lost_pkgs[0], "1.2-1")  # upstream moved on meanwhile
    mirror.publish(1002)
    with pytest.raises(ValueError):
        resend(dcfg, State(dcfg.root / "state.db"), "nope.blob")
    assert resend(dcfg, State(dcfg.root / "state.db"), lost.name) == [c.name for c in first + second]

    def ship() -> set[str]:
        before = set(dcfg.outbox.iterdir())
        assert send(dcfg) == 0
        sent = set()
        for c in sorted(set(dcfg.outbox.iterdir()) - before):
            with open(c, "rb") as f:
                f.read(4)
                sent |= {n.rsplit("/", 1)[1].rsplit("-", 3)[0] for n in tarfile.open(fileobj=f, mode="r|").getnames()
                         if n.endswith(".pkg.tar.zst")}
        return sent
    assert ship() == {f"c{i}" for i in range(6)}
    r = recv(rcfg)
    assert r.current_id() == "1002"
    assert (rcfg.root / f"current/core/os/x86_64/{lost_pkgs[0]}-1.2-1-x86_64.pkg.tar.zst").is_file()
    assert (rcfg.root / "current/core/os/x86_64/c5-1.1-1-x86_64.pkg.tar.zst").is_file()
    assert ship() == set()  # settled

    # a false alarm (the receiver has it all), upstream unchanged: still taken, under a new id
    mirror.pkg("core", "c0", "1.3-1")
    mirror.publish(1003)
    assert ship() == {"c0"}
    assert recv(rcfg).current_id() == "1003"
    last = sorted(p.name for p in (dcfg.root / "messages").iterdir())[-1].removesuffix(".json")
    assert resend(dcfg, State(dcfg.root / "state.db"), last) == [last]
    assert ship() == {"c0"}
    assert recv(rcfg).current_id() == "1003r2"
    assert ship() == set()


def test_lost_chunk_turns_up_after_resend(env):
    """The lost chunk arrives after all, in the middle of the resend: the resend's chunks name it
    stale, so it never goes in (going in would restart the receiver's copy for the old base)."""
    from arch_mirror_downloader.chunk import resend
    mirror, dcfg, rcfg = env
    for i in range(6):
        mirror.pkg("core", f"c{i}", "1.0-1")
    mirror.publish(1000)
    assert send(dcfg) == 0
    assert recv(rcfg).current_id() == "1000"
    before = set(dcfg.outbox.iterdir())
    for i in range(6):
        mirror.pkg("core", f"c{i}", "1.1-1")
    mirror.publish(1001)
    assert send(dcfg) == 0
    second = sorted(set(dcfg.outbox.iterdir()) - before)
    hold = dcfg.outbox.parent / "hold"
    hold.mkdir()
    lost = second[1]
    lost.rename(hold / lost.name)
    assert recv(rcfg).current_id() == "1000"
    resend(dcfg, State(dcfg.root / "state.db"), lost.name)
    before = set(dcfg.outbox.iterdir())
    assert send(dcfg) == 0
    third = sorted(set(dcfg.outbox.iterdir()) - before)
    assert len(third) >= 2
    for c in third[1:]:
        c.rename(hold / c.name)
    recv(rcfg)  # the first resend chunk is in
    (hold / lost.name).rename(lost)  # the lost one turns up
    r = recv(rcfg)
    assert dict(r.db.execute("SELECT name, status FROM chunks"))[lost.name] == "stale"
    for c in third[1:]:
        (hold / c.name).rename(c)
    r = recv(rcfg)
    assert r.current_id() == "1001r2"
    # and later snapshots still go in on top of it
    mirror.pkg("core", "c0", "1.2-1")
    mirror.publish(1002)
    assert send(dcfg) == 0
    assert recv(rcfg).current_id() == "1002"
    assert json.loads((dcfg.root / "messages" / f"{sorted(dcfg.outbox.iterdir())[-1].name}.json").read_text())["stale"] == []


def test_download_limit(env):
    import time
    mirror, dcfg, rcfg = env
    for i in range(6):
        mirror.pkg("core", f"c{i}", "1.0-1")  # 6 x 60 KiB, plus sigs and dbs
    mirror.publish(1000)
    t = time.monotonic()
    assert send(dcfg.model_copy(update={"download_limit": parse_size("200K")})) == 0
    assert time.monotonic() - t >= 1.5  # 360 KiB at 200 KiB/s
    assert recv(rcfg).current_id() == "1000"


def test_outbox_wait(env, tmp_path):
    """With outbox_wait, at most one chunk is ever in the outbox: the next waits until it's taken."""
    import time
    mirror, dcfg, rcfg = env
    for i in range(6):
        mirror.pkg("core", f"c{i}", "1.0-1")
    mirror.publish(1000)
    dcfg = dcfg.model_copy(update={"outbox_wait": True})
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    result: list[int] = []
    th = threading.Thread(target=lambda: result.append(send(dcfg)))
    th.start()
    most = 0
    while th.is_alive() or (dcfg.outbox.is_dir() and any(dcfg.outbox.iterdir())):
        if dcfg.outbox.is_dir():
            out = [p for p in dcfg.outbox.iterdir() if p.suffix == ".blob"]
            most = max(most, len(out))
            time.sleep(0.3)  # a slow transfer
            for p in out:
                p.rename(inbox / p.name)
        time.sleep(0.05)
    th.join()
    assert result == [0] and most == 1 and len(list(inbox.iterdir())) >= 2
    assert recv(rcfg.model_copy(update={"inbox": inbox})).current_id() == "1000"


def test_git_branch_entries(tmp_path):
    import subprocess
    from arch_mirror_downloader.aur import entry_name, sources
    assert entry_name("git:https://h/me/krdp.git") == ("krdp", "https://h/me/krdp.git", "", "")
    assert entry_name("git:git@github.com:me/pkgs.git#feature/x::krdp") == \
        ("pkgs", "git@github.com:me/pkgs.git", "krdp", "feature/x")
    # the rebuild check follows the branch's head, not the default branch's
    repo = tmp_path / "pkgs"
    git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True).stdout  # noqa: E731
    repo.mkdir()
    git("init", "-q", "-b", "main")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "main")
    git("checkout", "-q", "-b", "dev")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "dev")
    git("checkout", "-q", "main")  # HEAD: the default branch, as on a real remote
    cfg = DConfig(outbox=tmp_path, repos=["core", "extra"],
                  aur=[{"git": str(repo)}, {"git": str(repo), "branch": "dev"}, {"git": str(repo), "branch": "nope"}])
    src = sources(cfg, None, print)
    assert src[f"git:{repo}"] == git("rev-parse", "main")[:16]
    assert src[f"git:{repo}#dev"] == git("rev-parse", "dev")[:16]
    assert src[f"git:{repo}#nope"] == "unreachable"


def test_aur_git_objects(tmp_path):
    import yaml
    from arch_mirror_downloader.config import load
    (tmp_path / "c.yaml").write_text(yaml.safe_dump({"outbox": str(tmp_path), "aur": [
        "pfetch", {"git": "https://h/me/pkgs.git", "branch": "feature/x", "path": "krdp"},
        {"git": "git@github.com:me/krdp.git"}, {"local": "mine"}]}))
    # the strings the build records are keyed by, as 0.1.1 wrote them: existing builds carry over
    assert load(tmp_path / "c.yaml").aur == [
        "pfetch", "git:https://h/me/pkgs.git#feature/x::krdp", "git:git@github.com:me/krdp.git", "local:mine"]
    for bad in ({"git": "https://h/x.git", "brnach": "dev"}, {"branch": "dev"}, {"git": "https://h/x.git#dev"},
                {"local": "a", "git": "b"}, "git:https://h/old.git", "local:mine"):
        with pytest.raises(ValueError):
            DConfig(outbox=tmp_path, aur=[bad])
