from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, field_validator

DEFAULT_CONFIG = Path("/etc/arch-mirror-receiver/config.yaml")


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")

    inbox: Path  # where chunks arrive; only ever read (may be a read-only network share)
    root: Path = Path("/srv/arch-mirror")  # snapshots/, current -> serve ROOT/current over http
    chunk_magic: str = "AMC1"
    chunk_suffix: str = ".amc"
    keep: int = 3  # snapshots kept
    poll_interval: float = 30.0  # seconds between inbox scans (polling works on network shares)
    settle_seconds: float = 10.0  # a chunk modified more recently than this may still be arriving
    title: str = "Arch Linux mirror"
    url: str = ""  # how clients reach ROOT/current, for the pacman.conf snippet on the page

    @field_validator("chunk_magic")
    @classmethod
    def _magic(cls, v: str) -> str:
        if len(v.encode()) != 4:
            raise ValueError("chunk_magic must be exactly 4 bytes")
        return v

    @field_validator("chunk_suffix")
    @classmethod
    def _suffix(cls, v: str) -> str:
        if not v or "/" in v or v.endswith(".part"):
            raise ValueError("chunk_suffix must be non-empty, without / and not .part")
        return v


def load(path: Path) -> Config:
    return Config.model_validate(yaml.safe_load(path.read_text()) or {})
