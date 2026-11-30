"""Chunk format and repo database parsing, shared by arch-mirror-downloader and arch-mirror-receiver.

Both packages carry an identical copy of this file (a test keeps them in sync).

A chunk is CHUNK_MAGIC (4 bytes) followed by a POSIX tar. Payload members sit at their repo paths
(``core/os/x86_64/foo.pkg.tar.zst``); the last member is ``message.json``, a ``Message`` listing
every payload file with its sha256. The last chunk of a snapshot carries ``final``: the snapshot id,
upstream stamp, repos and the full file list.
"""

from __future__ import annotations

import tarfile
from pathlib import Path, PurePosixPath
from typing import Literal

from pydantic import BaseModel

MESSAGE = "message.json"
FORMAT = 1


class FileEntry(BaseModel):
    path: str
    sha256: str
    size: int
    repo: str = ""
    name: str = ""  # package name; empty for signatures and databases
    version: str = ""


class Final(BaseModel):
    id: str
    stamp: int
    repos: list[str]
    manifest: list[str]  # every file of the snapshot


class Message(BaseModel):
    format: Literal[1] = FORMAT
    chunk: str
    base: str  # snapshot id the receiver must be at, or "full"
    files: list[FileEntry]
    final: Final | None = None


def safe_member(name: str) -> bool:
    """A relative path that stays inside the extraction dir."""
    p = PurePosixPath(name)
    return bool(name) and not p.is_absolute() and ".." not in p.parts and "" not in name.split("/")


def parse_desc(text: str) -> dict[str, str]:
    """First value of each %KEY% block of a pacman desc file."""
    out: dict[str, str] = {}
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.startswith("%") and line.endswith("%") and i + 1 < len(lines):
            out[line.strip("%")] = lines[i + 1]
    return out


def parse_db(db: Path, repo: str) -> list[FileEntry]:
    """Every package a pacman repo database lists (gzip or plain tar; an empty db yields none)."""
    out = []
    # shortcut: no zstd dbs (Python < 3.14 tarfile can't read them); Arch serves gzip dbs
    with tarfile.open(db, "r:*") as t:
        for m in t:
            if m.isfile() and m.name.endswith("/desc"):
                f = t.extractfile(m)
                assert f is not None
                d = parse_desc(f.read().decode())
                out.append(FileEntry(path=f"{repo}/os/x86_64/{d['FILENAME']}", sha256=d.get("SHA256SUM", ""),
                                     size=int(d.get("CSIZE", 0)), repo=repo, name=d["NAME"], version=d["VERSION"]))
    return out
