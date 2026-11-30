from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .format import dump_defaults

DEFAULT_CONFIG = Path("/etc/arch-mirror-receiver/config.yaml")


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")

    inbox: Path = Field(description="Where chunks arrive; only ever read (a read-only network share is fine).",
                        examples=[Path("/mnt/inbox")])
    root: Path = Field(Path("/srv/arch-mirror"), description="snapshots/ and current; serve root/current over http.")
    chunk_magic: str = Field("AMC1", description="Must match the downloader.")
    chunk_suffix: str = Field(".amc", description="Chunk file name ending; must match the downloader.")
    keep: int = Field(3, description="Snapshots kept.")
    poll_interval: float = Field(30.0, description="Seconds between inbox scans (polling works on network shares).")
    settle_seconds: float = Field(10.0, description="A chunk modified more recently than this may still be arriving.")
    title: str = Field("Arch Linux mirror", description="Shown on the status page.")
    url: str = Field("", description="How clients reach root/current, for the page's pacman.conf snippet.")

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


def default_yaml() -> str:
    return dump_defaults(Config, f"arch-mirror-receiver config: {DEFAULT_CONFIG}")


def load(path: Path) -> Config:
    """The config at path; a missing or invalid one ends the program with a short message."""
    try:
        return Config.model_validate(yaml.safe_load(path.read_text()) or {})
    except FileNotFoundError:
        raise SystemExit(f"arch-mirror-receiver: no config at {path}; "
                         f"start from: arch-mirror-receiver default-config > {path}")
    except yaml.YAMLError as e:
        raise SystemExit(f"arch-mirror-receiver: {path} is not valid YAML: {e}")
    except ValidationError as e:
        problems = "\n".join(f"  {'.'.join(map(str, x['loc'])) or 'config'}: {x['msg']}" for x in e.errors())
        raise SystemExit(f"arch-mirror-receiver: {path}:\n{problems}")
