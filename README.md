# arch-mirror

A full Arch Linux mirror (core, extra, multilib and their `-debug` repos) as consistent snapshots,
plus an `[aur]` repo built against each snapshot, and small deltas for carrying updates into
airgapped mirrors.

## Why snapshots

Upstream changes many times a day, so a plain `rsync` can catch it mid-update and leave a mirror
whose databases and package files don't match. `arch-mirror sync` repeats its rsync pass until one
starts and ends on the same upstream `lastupdate`, then checks every package against the sha256 in
its repo database. Only then does it publish the result as a new snapshot and switch the
`current` symlink. Clients always see one complete upstream state, old or new, never a mix.

Snapshots are named by upstream's `lastupdate` value (a Unix timestamp); rebuilding the same
upstream state (after an AUR list or local PKGBUILD change) adds a suffix: `<stamp>r2`, `r3`...
Published snapshots are never replaced. Exported snapshots keep their id on the receiving mirror. Unchanged files are hardlinked between snapshots: each snapshot
costs only the disk space of what changed. The first full sync is about 230 GB.

## Install

Runs on any systemd Linux with GNU coreutils and tar, rsync, util-linux (flock) and docker; the
host does not have to be Arch. On Ubuntu: `sudo apt install rsync docker.io make`. Then:

```sh
sudo make install                        # PREFIX=/usr/local by default
sudo systemctl enable --now arch-mirror.timer
```

`make install` puts the script in `PREFIX/bin`, the units in `/etc/systemd/system`, creates the
`arch-mirror` system user (in the `docker` group) and `/srv/arch-mirror`. An existing
`/etc/arch-mirror` config is never overwritten.

`sudo make uninstall` stops the timer and removes everything install put in place except the
config, the mirror data and the user, which it names so you can remove them by hand.

The timer runs `arch-mirror sync` daily (with up to an hour of random delay). For weekly runs:
`sudo systemctl edit arch-mirror.timer` and add

```ini
[Timer]
OnCalendar=
OnCalendar=weekly
```

Run a sync now: `sudo systemctl start arch-mirror` and follow it with
`journalctl -fu arch-mirror`. Check the state with `arch-mirror status`.

Settings are in `/etc/arch-mirror/arch-mirror.conf`. The service writes only under `ROOT`
(`/srv/arch-mirror`); if you move it, give the `arch-mirror` user write access to the new place.

## Upstream mirrors

`UPSTREAMS` in the config is an ordered list of rsync mirrors; a sync uses the first one that
delivers a consistent snapshot and falls back to the next on errors. Every mirror must carry all
repos in `REPOS`, and only some carry the `-debug` repos. A mirror that is behind the current
snapshot is skipped, so a lagging mirror never rolls the snapshot back (the fastest mirrors are not
always the most current; the next run catches up).

The shipped list was ranked from one site. Rank from your host (about 30 s per mirror) and reorder:

```sh
arch-mirror rank                       # the configured list
arch-mirror rank rsync://a/ rsync://b/ # any candidates (the config lists more)
```

## Serving

Serve `ROOT/current/` over http with any web server. Clients:

```ini
[core]
Server = http://mirror.example/$repo/os/$arch
[extra]
Server = http://mirror.example/$repo/os/$arch
# likewise multilib, core-debug, extra-debug, multilib-debug

[aur]
SigLevel = Optional TrustAll   # built locally, unsigned
Server = http://mirror.example/$repo/os/$arch
```

## AUR and local packages

List packages in `/etc/arch-mirror/aur-packages`, one per line:

```
yay                 # from the AUR
local:my-tool       # from /etc/arch-mirror/pkgbuilds/my-tool/PKGBUILD (and any files next to it)
git:https://example.com/my-tool.git                 # a git repo with a PKGBUILD at the top
git:https://example.com/app.git::pkg/arch           # ... in a directory of the repo
git:https://example.com/app.git::pkg/make-pkgbuild  # ... written by a script in the repo
```

`git:` entries clone the repo's default branch inside the build container. After `::` comes a
directory holding the PKGBUILD, or an executable in the repo that writes a PKGBUILD directory to
the path it gets as its argument (for a PKGBUILD that packages the repo itself). The entry's name
in logs is the repo name. A new commit on the default branch triggers a rebuild on the next run
(checked with `git ls-remote`, so the host needs git).

Each sync builds all of them, in order, against the new snapshot, in throwaway containers whose
only package source is that snapshot, and publishes them as the snapshot's `[aur]` repo. Builds
therefore always match the repos they are published with. A package that depends on another
listed package needs that one listed above it. Editing a local PKGBUILD directory triggers a
rebuild on the next run even if upstream hasn't changed. Local packages never need to be public:
a PKGBUILD can point its `source=` at an internal git server, or ship its sources in its directory.

If a package fails to build, the snapshot keeps that package's build from the previous snapshot,
and the sync still publishes, but the run exits with status 2 so the systemd unit shows as failed.
Debug packages of these builds land in `[aur]` too.

Each build gets a higher `pkgrel` than the last (`pkgrel=1` becomes `1.<build time>`), so
`pacman -Syu` on the clients installs the rebuild made against their new snapshot instead of
keeping one built against older libraries.

AUR PKGBUILDs are code from strangers. They run as an unprivileged user in a container, but
the container has network access and the host's docker daemon starts it: review what you list.

## Airgapped mirrors

On the online mirror, export what the offline one lacks (`BASE` is the `current` id that
`arch-mirror status` prints on the offline mirror; `full` the first time):

```sh
arch-mirror export BASE /media/disk
```

On the offline mirror (with arch-mirror installed, or using the copy of the script the export
includes):

```sh
arch-mirror apply /media/disk/<stamp>
```

`apply` hardlinks the previous snapshot, adds the new files, deletes what the new state no longer
has, verifies every checksum, and only then switches `current`. If verification fails, `current`
stays where it was. It refuses a delta made for a different base. The online mirror must still
keep the offline mirror's snapshot (`KEEP`, default 3) to export a delta against it.

## Dependencies

bash, GNU coreutils/tar/findutils, rsync, util-linux (flock), docker, systemd, and git for
`git:` entries. Nothing is pinned to a version, and the host distribution doesn't matter.
