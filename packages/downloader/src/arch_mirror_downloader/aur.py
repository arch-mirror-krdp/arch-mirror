"""AUR, local and git PKGBUILDs, built in throwaway containers against a pacman Server line."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Callable

from .config import Config

PREP = r"""
{ printf "[options]\nArchitecture = auto\nSigLevel = Required DatabaseOptional\nLocalFileSigLevel = Optional\n"
  for r in $REPOS; do printf "[%s]\nServer = %s\n" "$r" "$SERVER"; done; } > /etc/pacman.conf
pacman-key --init >/dev/null 2>&1; pacman-key --populate archlinux >/dev/null 2>&1
# keyring first: packages may be signed by keys the base image predates
pacman -Sy --noconfirm archlinux-keyring >/dev/null && pacman -Suu --noconfirm >/dev/null
[ -z "$NEED_GIT" ] || pacman -S --needed --noconfirm git >/dev/null   # git: entries
useradd -m builder && echo "builder ALL=(ALL) NOPASSWD: /usr/bin/pacman" > /etc/sudoers.d/builder
"""

BUILD = r"""
# packages built earlier in this run, for AUR packages that depend on them
[ -f /aur/aur.db ] && printf "[aur]\nSigLevel = Optional TrustAll\nServer = file:///aur\n" >> /etc/pacman.conf && pacman -Sy >/dev/null
cd /home/builder
if [ -d /local ]; then
  cp -r /local src && chown -R builder: src
elif [ -n "$GIT" ]; then
  # SUB: a directory with the PKGBUILD, or a script in the repo that writes one to the dir it is given
  su builder -c "git clone -q \"$GIT\" repo" || { echo "$P: cannot clone $GIT" >&2; exit 1; }
  if [ -z "$SUB" ]; then mv repo src
  elif [ -d "repo/$SUB" ]; then mv "repo/$SUB" src
  else su builder -c "cd repo && \"./$SUB\" /home/builder/src" >&2; fi
  [ -f src/PKGBUILD ] || { echo "$P: no PKGBUILD from $GIT ${SUB:-(top level)}" >&2; exit 1; }
else
  su builder -c "curl -fsSL \"$AUR_URL/cgit/aur.git/snapshot/$P.tar.gz\" | tar -xz && mv \"$P\" src" \
    && [ -f src/PKGBUILD ] || { echo "$P: not found on the AUR" >&2; exit 1; }
fi
# REL: each rebuild gets a higher pkgrel (1 -> 1.<time>), so clients upgrade to it
sed -i -E "s/^pkgrel=[\"\x27]?([0-9]+)(\.[0-9]+)?[\"\x27]?[[:space:]]*(#.*)?\$/pkgrel=\1.$REL/" src/PKGBUILD
keys=$(cd src && su builder -c "makepkg --printsrcinfo" | sed -n "s/^\tvalidpgpkeys = //p")
[ -z "$keys" ] || su builder -c "gpg -q --recv-keys $keys" >/dev/null 2>&1 || true
if [ -n "$V" ]; then su builder -c "cd src && makepkg -s --noconfirm" >&2
else su builder -c "cd src && makepkg -s --noconfirm >makepkg.log 2>&1" || { tail -40 src/makepkg.log >&2; exit 1; }; fi
cp src/*.pkg.tar.zst /aur/
(cd src && ls *.pkg.tar.zst) > "/aur/.$P.files"
repo-add -q /aur/aur.db.tar.gz src/*.pkg.tar.zst
chown -R "$OWNER" /aur
"""

INDEX = r"""
rm -f /aur/aur.*; shopt -s nullglob; f=(/aur/*.pkg.tar.zst)
if [ ${#f[@]} -gt 0 ]; then repo-add -q /aur/aur.db.tar.gz "${f[@]}"
else tar -czf /aur/aur.db.tar.gz -T /dev/null; tar -czf /aur/aur.files.tar.gz -T /dev/null
  ln -s aur.db.tar.gz /aur/aur.db; ln -s aur.files.tar.gz /aur/aur.files; fi
chown -R "$OWNER" /aur
"""


def entry_name(entry: str) -> tuple[str, str, str]:
    """(name, git url, git subpath) of an aur list entry; name '' if invalid."""
    git = sub = ""
    if entry.startswith("local:"):
        name = entry[6:]
    elif entry.startswith("git:"):
        git, _, sub = entry[4:].partition("::")
        name = re.sub(r"\.git$", "", re.split(r"[/:]", git)[-1])
    else:
        name = entry
    if not name or "/" in name or name.startswith("."):
        name = ""
    return name, git, sub


def aur_state(cfg: Config) -> str:
    """The list, plus what makes an entry rebuild: a local dir's contents, a git repo's HEAD."""
    out = []
    for e in cfg.aur:
        extra = ""
        if e.startswith("local:"):
            d = cfg.pkgbuild_dir / e[6:]
            h = hashlib.sha256()
            for f in sorted(p for p in d.rglob("*") if p.is_file()) if d.is_dir() else []:
                h.update(str(f.relative_to(d)).encode() + b"\0" + f.read_bytes())
            extra = h.hexdigest()[:16]
        elif e.startswith("git:"):
            url = e[4:].partition("::")[0]
            r = subprocess.run(["git", "ls-remote", url, "HEAD"], capture_output=True, text=True, timeout=60)
            extra = r.stdout[:16]
        out.append(f"{e} {extra}".strip())
    return "\n".join(out)


def build_aur(cfg: Config, out: Path, prev: Path, tag: str, server: str, log: Callable[[str], None],
              verbose: bool) -> bool:
    """Build every entry of cfg.aur into out (a pacman repo); a failed one keeps its build from prev.
    False if any failed."""
    d = cfg.docker
    img = f"arch-mirror-builder:{tag}"
    owner = f"{os.getuid()}:{os.getgid()}"
    repos = " ".join(r for r in cfg.repos if not r.endswith("-debug"))
    need_git = "1" if any(e.startswith("git:") for e in cfg.aur) else ""
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    run = [d, "run", "--rm", "--security-opt", "label=disable", "-v", f"{out}:/aur"]
    quiet = {"stdout": subprocess.DEVNULL}

    try:
        subprocess.run([d, "pull", "-q", cfg.builder_image], check=True, **quiet)
        subprocess.run([d, "rm", "-f", "arch-mirror-prep"], capture_output=True)
        # one base image per run: the builder's packages are what SERVER has now
        subprocess.run([d, "run", "--name", "arch-mirror-prep", "--security-opt", "label=disable",
                        "-e", f"REPOS={repos}", "-e", f"SERVER={server}", "-e", f"NEED_GIT={need_git}",
                        cfg.builder_image, "bash", "-euc", PREP], check=True)
        subprocess.run([d, "commit", "arch-mirror-prep", img], check=True, **quiet)
        ready = True
    except (subprocess.CalledProcessError, OSError) as e:
        log(f"aur: cannot set up the builder ({e.__class__.__name__}; its output is above); "
            f"every package keeps its previous build")
        ready = False
    subprocess.run([d, "rm", "-f", "arch-mirror-prep"], capture_output=True)

    failed = []
    for e in cfg.aur:
        name, git, sub = entry_name(e)
        if not ready:
            ok = False
        elif not name:
            log(f"aur: bad entry {e!r}")
            ok = False
        elif e.startswith("local:") and not (cfg.pkgbuild_dir / name / "PKGBUILD").is_file():
            log(f"aur: {e}: no {cfg.pkgbuild_dir / name}/PKGBUILD")
            ok = False
        else:
            log(f"aur: building {e}")
            src = ["-v", f"{cfg.pkgbuild_dir / name}:/local:ro"] if e.startswith("local:") else []
            # AUR PKGBUILDs are untrusted code: built as an unprivileged user in a throwaway container
            env = {"P": name, "GIT": git, "SUB": sub, "REL": str(int(time.time())), "AUR_URL": cfg.aur_url,
                   "OWNER": owner, "V": "1" if verbose else ""}
            ok = subprocess.run([*run, *src, *[a for k, v in env.items() for a in ("-e", f"{k}={v}")],
                                 img, "bash", "-euc", BUILD]).returncode == 0
        if ok:
            continue
        failed.append(e)
        files = prev / f".{name}.files" if name else None
        if files and files.is_file():
            log(f"aur: {e} not built, keeping the previous build")
            for f in [*files.read_text().split(), files.name]:
                os.link(prev / f, out / f)
        else:
            log(f"aur: {e} not built and has no previous build")
    # the db from scratch over everything that ended up here (built and carried over)
    subprocess.run([*run, "-e", f"OWNER={owner}", img if ready else cfg.builder_image, "bash", "-euc", INDEX],
                   check=True)
    for f in ("aur.db", "aur.files"):  # real files, not symlinks: they travel in chunks
        p = out / f
        if p.is_symlink():
            target = out / os.readlink(p)
            p.unlink()
            shutil.copyfile(target, p)
    r = subprocess.run([d, "image", "ls", "--format", "{{.Repository}}:{{.Tag}}"], capture_output=True, text=True)
    old = [i for i in r.stdout.split() if i.startswith("arch-mirror-builder:") and i != img]
    if old:
        subprocess.run([d, "rmi", *old], capture_output=True)
    if failed:
        log(f"aur: failed: {' '.join(failed)}")
    return not failed
