from __future__ import annotations

import re
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, field_validator

DEFAULT_CONFIG = Path("/etc/arch-mirror-downloader/config.yaml")
_UNITS = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}


def parse_size(v: int | str) -> int:
    """40G, 100M, 512K, 1.5G or plain bytes."""
    if isinstance(v, int):
        return v
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([KMGT]?)(?:i?B)?\s*", str(v), re.I)
    if not m:
        raise ValueError(f"not a size: {v!r}")
    return int(float(m[1]) * _UNITS[m[2].upper()])


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")

    root: Path = Path("/var/lib/arch-mirror-downloader")  # state, databases, AUR builds, the open chunk
    outbox: Path  # finished chunks are moved here (one-way: never read back)
    upstreams: list[str] = ["https://mirror.rackspace.com/archlinux/"]  # tried in order
    repos: list[str] = ["core", "extra", "multilib", "core-debug", "extra-debug", "multilib-debug"]
    chunk_limit: int = parse_size("40G")
    chunk_magic: str = "AMC1"
    chunk_prefix: str = "am-"
    chunk_suffix: str = ".amc"
    user_agent: str = "pacman/7.0.0 (Linux x86_64) libalpm/15.0.0"
    parallel_downloads: int = 5
    batch_size: int = parse_size("1G")  # downloaded before packing: local disk = chunk_limit + this
    aur: list[str] = []  # name | local:<dir in pkgbuild_dir> | git:<url>[::<subdir or script>]
    pkgbuild_dir: Path = Path("/etc/arch-mirror-downloader/pkgbuilds")
    docker: str = "docker"
    builder_image: str = "docker.io/archlinux/archlinux:base-devel"
    aur_url: str = "https://aur.archlinux.org"

    @field_validator("chunk_limit", "batch_size", mode="before")
    @classmethod
    def _size(cls, v: int | str) -> int:
        return parse_size(v)

    @field_validator("chunk_magic")
    @classmethod
    def _magic(cls, v: str) -> str:
        if len(v.encode()) != 4:
            raise ValueError("chunk_magic must be exactly 4 bytes")
        return v

    @field_validator("chunk_suffix", "chunk_prefix")
    @classmethod
    def _name_part(cls, v: str) -> str:
        if "/" in v:
            raise ValueError("no / in chunk names")
        return v

    @field_validator("chunk_suffix")
    @classmethod
    def _suffix(cls, v: str) -> str:
        if not v or v.endswith(".part"):
            raise ValueError("chunk_suffix must be non-empty and not .part (used while moving)")
        return v

    @field_validator("upstreams")
    @classmethod
    def _upstreams(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("at least one upstream")
        return [u.rstrip("/") for u in v]


def load(path: Path) -> Config:
    return Config.model_validate(yaml.safe_load(path.read_text()) or {})
