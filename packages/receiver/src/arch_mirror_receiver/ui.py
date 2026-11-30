"""snapshot.json, index.html and style.css at the root of each published snapshot."""

from __future__ import annotations

import time
from datetime import datetime, timezone
from html import escape
from importlib.resources import files
from pathlib import Path

from pydantic import BaseModel

from .config import Config
from .format import FileEntry, Final


class RepoInfo(BaseModel):
    name: str
    packages: int
    size: int


class Change(BaseModel):
    repo: str
    name: str
    old: str | None  # None: new package
    new: str | None  # None: removed


class Package(BaseModel):
    name: str
    version: str
    size: int


class Snapshot(BaseModel):
    id: str
    stamp: int
    published: str
    repos: list[RepoInfo]
    aur: list[Package]
    changes: list[Change]
    chunks: list[str]
    kept: list[str]

    @classmethod
    def build(cls, final: Final, pkgs: dict[str, list[FileEntry]], prev: dict[tuple[str, str], str],
              chunks: list[str], cfg: Config, kept: list[str]) -> "Snapshot":
        now = {(e.repo, e.name): e.version for es in pkgs.values() for e in es}
        changes = [] if not prev else [
            Change(repo=k[0], name=k[1], old=prev.get(k), new=now.get(k))
            for k in sorted(set(now) | set(prev)) if prev.get(k) != now.get(k)]
        return cls(id=final.id, stamp=final.stamp, published=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                   repos=[RepoInfo(name=r, packages=len(es), size=sum(e.size for e in es)) for r, es in pkgs.items()],
                   aur=[Package(name=e.name, version=e.version, size=e.size) for e in pkgs.get("aur", [])],
                   changes=changes, chunks=chunks, kept=sorted(set(kept) | {final.id}))


def human(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TiB"


def _rows(rows: list[list[str]]) -> str:
    return "\n".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)


def render(s: Snapshot, cfg: Config) -> str:
    e = escape
    upstream = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(s.stamp))
    total = sum(r.size for r in s.repos)
    url = cfg.url.rstrip("/") or "http://THIS-HOST"
    conf = "\n".join(f"[{r.name}]\n" + ("SigLevel = Optional TrustAll\n" if r.name == "aur" else "")
                     + f"Server = {url}/$repo/os/$arch" for r in s.repos)
    shown = s.changes[:500]
    changes = _rows([[e(c.repo), e(c.name), e(c.old or "new"), e(c.new or "removed")] for c in shown])
    more = f"<p class=muted>and {len(s.changes) - len(shown)} more</p>" if len(s.changes) > len(shown) else ""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(cfg.title)} · {e(s.id)}</title><link rel="stylesheet" href="style.css"></head>
<body><main>
<header><h1>{e(cfg.title)}</h1><p class=muted>Arch Linux repositories, one consistent upstream state</p></header>
<section class=cards>
  <div><span>Snapshot</span><b>{e(s.id)}</b></div>
  <div><span>Upstream state</span><b>{upstream}</b></div>
  <div><span>Updated here</span><b>{e(s.published.replace("T", " ").replace("+00:00", " UTC"))}</b></div>
  <div><span>Packages</span><b>{sum(r.packages for r in s.repos)}</b></div>
  <div><span>Size</span><b>{human(total)}</b></div>
</section>
<section><h2>Repositories</h2>
<table><thead><tr><th>Repo</th><th>Packages</th><th>Size</th></tr></thead><tbody>
{_rows([[f'<a href="{e(r.name)}/os/x86_64/">{e(r.name)}</a>', str(r.packages), human(r.size)] for r in s.repos])}
</tbody></table></section>
<section><h2>Changes in this snapshot</h2>
{f'<table><thead><tr><th>Repo</th><th>Package</th><th>Was</th><th>Now</th></tr></thead><tbody>{changes}</tbody></table>{more}'
 if s.changes else '<p class=muted>First snapshot here, or nothing changed.</p>'}
</section>
{f'''<section><h2>Built here (AUR and local)</h2>
<table><thead><tr><th>Package</th><th>Version</th><th>Size</th></tr></thead><tbody>
{_rows([[e(p.name), e(p.version), human(p.size)] for p in s.aur])}
</tbody></table></section>''' if s.aur else ''}
<section><h2>Use it</h2><pre>{e(conf)}</pre></section>
<footer class=muted>Arrived in {len(s.chunks)} chunk(s): {e(", ".join(s.chunks))} ·
snapshots kept: {e(", ".join(s.kept))} · <a href="snapshot.json">snapshot.json</a></footer>
</main></body></html>
"""


def write_site(dest: Path, s: Snapshot, cfg: Config) -> None:
    (dest / "snapshot.json").write_text(s.model_dump_json(indent=1))
    (dest / "index.html").write_text(render(s, cfg))
    (dest / "style.css").write_text(files(__package__).joinpath("style.css").read_text())
