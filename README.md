# arch-mirror

A full Arch Linux mirror (core, extra, multilib and their `-debug` repos) as consistent snapshots,
plus an `[aur]` repo built against each snapshot, and chunked deltas for carrying updates into
airgapped mirrors. A host with a small disk can feed an airgapped mirror without holding a copy
(see [Small-disk mode](#small-disk-mode)).

## Why snapshots

Upstream changes many times a day, so a plain copy can catch it mid-update and leave a mirror
whose databases and package files don't match. `arch-mirror sync` fetches all repo databases
until a round starts and ends on the same upstream `lastupdate`, downloads exactly the files those
databases list (over http(s) with curl, identifying as pacman, 5 at a time), and checks every
package against the sha256 in its repo database. Only then does it publish the result as a new snapshot and switch the
`current` symlink. Clients always see one complete upstream state, old or new, never a mix.

Snapshots are named by upstream's `lastupdate` value (a Unix timestamp); rebuilding the same
upstream state (after an AUR list or local PKGBUILD change) adds a suffix: `<stamp>r2`, `r3`...
Published snapshots are never replaced. Exported snapshots keep their id on the receiving mirror. Unchanged files are hardlinked between snapshots: each snapshot
costs only the disk space of what changed. The first full sync is about 230 GB.

Checksums are cached in `ROOT/.hashes` by inode, mtime and size, so a file is hashed once in its
life: a retry or the next day's sync reads only new files.

## Install

Runs on any systemd Linux with GNU coreutils and tar, curl, util-linux (flock) and docker; the
host does not have to be Arch. On Ubuntu: `sudo apt install curl docker.io make`. Then:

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

`UPSTREAMS` in the config is an ordered list of http(s) mirrors; a sync uses the first one that
delivers a consistent snapshot and falls back to the next on errors. Every mirror must carry all
repos in `REPOS`, and only some carry the `-debug` repos. A mirror that is behind the current
snapshot is skipped, so a lagging mirror never rolls the snapshot back (the fastest mirrors are not
always the most current; the next run catches up).

The shipped list was ranked from one site. Rank from your host (about 30 s per mirror) and reorder:

```sh
arch-mirror rank                       # the configured list
arch-mirror rank https://a/ https://b/ # any candidates (the config lists more)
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

Updates travel as chunks: a GNU tar with `CHUNK_MAGIC` (4 bytes, default `AMC1`) in front, at most
`CHUNK_LIMIT` (default 40G) each, unless one file alone is bigger. Each chunk ends with a
`MESSAGE` listing every file it carries with its sha256, size, repo, package name and version;
the last chunk of a snapshot also carries the full file list (`MANIFEST`), the snapshot id and
stamp, and a copy of the script.

On the online mirror, export what the offline one lacks (`BASE` is the `current` id that
`arch-mirror status` prints on the offline mirror; `full` the first time):

```sh
arch-mirror export BASE /media/disk      # writes /media/disk/<id>-000001.amc ...
```

On the offline mirror (with arch-mirror installed, or the copy of the script the last chunk
carries):

```sh
arch-mirror apply /media/disk/*.amc
```

`apply` checks the magic and every file against the chunk's `MESSAGE` (a damaged chunk is
rejected whole), adds the files to a hardlinked copy of the previous snapshot, and once the last
chunk is in, deletes what the new state no longer has, verifies every checksum, and only then
switches `current`. Chunks can come in any order and over several runs; until all are in, or if
verification fails, `current` stays where it was. It refuses chunks made for a different base. The
online mirror must still keep the offline mirror's snapshot (`KEEP`, default 3) to export a delta
against it. Without the script, a chunk opens with `tail -c +5 FILE | tar -x`.

## Small-disk mode

For a downloader whose disk can't hold the mirror, with output that leaves through a one-way path
(a directory that something else carries away; it is never read back). Set in the config:

```sh
OUTBOX=/mnt/oneway     # chunks are moved here when full
CHUNK_LIMIT=40G        # local disk for the chunk being filled
```

`sync` then keeps no snapshots. Each run:

1. Builds the AUR packages first, against live upstream (there's no local copy to build against).
   The databases are fetched after the builds, so the shipped snapshot is never older than what
   the builds linked against. Small leftover risk: a soname bump landing in the minutes between
   the build and the database fetch breaks that one package until the next sync.
2. Fetches the databases and downloads every package (and its `.sig`) whose version hasn't been
   moved yet, in batches of up to 1 GB, checking each against its sha256 and appending it to the
   chunk being filled. A full chunk is closed and moved to `OUTBOX`.
3. The last chunk adds the AUR builds, the databases and the `MANIFEST`.

`ROOT/moved.db` records the newest version moved out of each package (repo, name, version, file,
sha256, chunk, time), written only after its chunk has been moved, so the next run downloads only
new versions. An interrupted run continues the open chunk where it stopped; nothing already in it
is downloaded again. Every chunk's `MESSAGE` is also kept in `ROOT/messages/` on both sides, as a
record of what moved when.

The receiving mirror runs `arch-mirror apply` on the chunks, as above. If a chunk is lost on the
way, `apply` names the missing files; on the downloader `rm ROOT/moved.db ROOT/last-id` makes the
next sync send everything again (as base `full`).

Disk needed: `CHUNK_LIMIT` + 1 GB of downloads + about 1 GB of databases + docker storage for the
builder image and the largest AUR build. The first run moves the whole mirror (about 230 GB, so 6
chunks at 40G); a daily update is usually a few GB, one chunk.

Interactive runs (stderr a terminal) show curl's progress, each file as it goes into a chunk, and
makepkg's output live; under systemd they log one line per batch and per chunk.

## Dependencies

bash, GNU coreutils/tar/findutils, curl (7.83+), util-linux (flock), docker, systemd, and git for
`git:` entries. `tests/test.sh` runs the sync, chunk and apply paths against a fake local mirror
(needs python3). Nothing is pinned to a version, and the host distribution doesn't matter.
