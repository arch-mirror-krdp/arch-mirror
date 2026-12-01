from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .format import dump_defaults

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


class LocalEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    local: str


class GitEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    git: str
    branch: str = ""
    path: str = ""

    @field_validator("git")
    @classmethod
    def _url(cls, v: str) -> str:
        if not v or "#" in v or "::" in v:
            raise ValueError("a git url, without # or ::")
        return v


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_default=True)

    root: Path = Field(Path("/var/lib/arch-mirror-downloader"),
                       description="State db, databases, AUR builds and the chunk being filled.")
    outbox: Path = Field(description="Finished chunks are moved here (only read with outbox_wait).",
                         examples=[Path("/mnt/oneway")])
    upstreams: list[str] = Field(
        ["https://at.arch.mirror.kescher.at/", "https://mirror.accum.se/mirror/archlinux/",
         "https://ftp.linux.edu.lv/archlinux/", "https://mirror.bahnhof.net/pub/archlinux/",
         "https://ftp.linux.cz/pub/linux/arch/", "https://mirror.rackspace.com/archlinux/",
         "https://mirrors.kernel.org/archlinux/"],
        description="http(s) mirrors, tried in order. Each must carry every repo below (few have the\n"
                    "-debug repos). Re-rank from your host: arch-mirror-downloader rank")
    repos: list[str] = Field(["core", "extra", "multilib", "core-debug", "extra-debug", "multilib-debug"],
                             description="Repos to mirror (x86_64).")
    chunk_limit: int = Field("40G", description="Largest chunk (K, M, G, T); a single bigger file goes alone.\n"
                                                "Local disk needed: this + batch_size + ~1 GB + docker storage.")
    chunk_magic: str = Field("AMC1", description="Exactly 4 bytes at the start of every chunk; the receiver must match.")
    chunk_prefix: str = Field("am-", description="Chunk file names: <prefix><YYYYmmdd-HHMMSS UTC>-<seq><suffix>.")
    chunk_suffix: str = Field(".amc", description="Chunk file name ending; the receiver must match.")
    user_agent: str = Field("pacman/7.0.0 (Linux x86_64) libalpm/15.0.0", description="Downloads identify as this.")
    parallel_downloads: int = Field(5, description="Files downloaded at once.")
    batch_size: int = Field("1G", description="Most bytes downloaded but not yet packed into the chunk (local disk\n"
                                              "on top of chunk_limit). Downloads go on while the chunk is written.")
    download_limit: int = Field(0, description="Most bytes per second downloaded from upstream, all downloads\n"
                                               "together (K, M, G); 0 = no limit. AUR builds are not limited.")
    outbox_wait: bool = Field(False, description="Ship a chunk only once the outbox has no chunk in it (the transfer\n"
                                                 "took the last one). Downloading goes on meanwhile, up to batch_size.")
    aur: list[str] = Field([], description=(
        "Packages built first each run, against live upstream, in throwaway containers (in order):\n"
        "  - name               an AUR package\n"
        "  - local: <dir>       pkgbuild_dir/<dir>/PKGBUILD\n"
        "  - git: <url>         a git repo with a PKGBUILD at the top, from its default branch\n"
        "    branch: <branch>   ... from this branch instead (optional)\n"
        "    path: <path>       ... in directory <path>, or written by script <path> (optional)\n"
        "AUR PKGBUILDs are code from strangers: review what you list."))
    aur_rebuild: Literal["changed", "always"] = Field("changed", description=(
        "changed: rebuild an entry only when its source changed (new AUR version, edited local dir,\n"
        "new git commit), one of its dependencies got a new version, or its last build failed.\n"
        "always: rebuild every entry on every run."))
    pkgbuild_dir: Path = Field(Path("/etc/arch-mirror-downloader/pkgbuilds"), description="Where local entries live.")
    docker: str = Field("docker", description="Container runtime for AUR builds.")
    builder_image: str = Field("docker.io/archlinux/archlinux:base-devel",
                               description="Builder base image (an Arch base-devel image).")
    aur_url: str = Field("https://aur.archlinux.org", description="Where AUR entries are fetched from.")

    @field_validator("chunk_limit", "batch_size", "download_limit", mode="before")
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

    @field_validator("aur", mode="before")
    @classmethod
    def _aur_objects(cls, v: list) -> list:
        """A string is an AUR package. {local} and {git, branch, path} objects become the strings the build
        records are keyed by (local:<dir>, git:<url>#<branch>::<path>), so their builds carry over."""
        out = []
        for e in v if isinstance(v, list) else [v]:
            if isinstance(e, str) and e.startswith(("git:", "local:")):
                raise ValueError(f"{e!r}: git and local entries are objects: "
                                 "{git: <url>, branch: <branch>, path: <path>} or {local: <dir>}")
            if isinstance(e, dict) and "local" in e:
                e = f"local:{LocalEntry.model_validate(e).local}"
            elif isinstance(e, dict):
                g = GitEntry.model_validate(e)
                e = f"git:{g.git}" + (f"#{g.branch}" if g.branch else "") + (f"::{g.path}" if g.path else "")
            out.append(e)
        return out

    @model_validator(mode="after")
    def _git_needs_extra(self) -> "Config":
        if any(e.startswith("git:") for e in self.aur) and "extra" not in self.repos:
            raise ValueError("git entries in aur need extra in repos (the builder installs git from extra)")
        return self

    @field_validator("upstreams")
    @classmethod
    def _upstreams(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("at least one upstream")
        return [u.rstrip("/") for u in v]


def default_yaml() -> str:
    return dump_defaults(Config, f"arch-mirror-downloader config: {DEFAULT_CONFIG}")


def load(path: Path) -> Config:
    """The config at path; a missing or invalid one ends the program with a short message."""
    try:
        return Config.model_validate(yaml.safe_load(path.read_text()) or {})
    except FileNotFoundError:
        raise SystemExit(f"arch-mirror-downloader: no config at {path}; "
                         f"start from: arch-mirror-downloader default-config > {path}")
    except yaml.YAMLError as e:
        raise SystemExit(f"arch-mirror-downloader: {path} is not valid YAML: {e}")
    except ValidationError as e:
        problems = "\n".join(f"  {'.'.join(map(str, x['loc'])) or 'config'}: {x['msg']}" for x in e.errors())
        raise SystemExit(f"arch-mirror-downloader: {path}:\n{problems}")
