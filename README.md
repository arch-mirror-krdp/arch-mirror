# arch-mirror

Consistent snapshots of the full Arch Linux repos (core, extra, multilib and their `-debug`
repos), plus packages built from the AUR, local or git PKGBUILDs, carried to an airgapped mirror
through a one-way path.

| package | where it runs | what it does |
|---|---|---|
| [arch-mirror-downloader](packages/downloader) | online host, small disk | builds AUR packages, downloads new package versions, ships them as size-limited chunks to an outbox (systemd timer) |
| [arch-mirror-receiver](packages/receiver) | offline mirror | polls an inbox (read-only is fine), verifies chunks, publishes snapshots, writes a status page (systemd service) |

What happens between the outbox and the inbox (a data diode, a share, a courier with a disk) is
up to you. Both sides are configured with YAML; `chunk_magic` and `chunk_suffix` must match.

## Why snapshots

Upstream changes many times a day; a plain copy can catch it mid-update and leave databases and
packages that don't match. The downloader fetches all databases until a round starts and ends on
the same upstream `lastupdate`, and downloads exactly what they list. The receiver switches
`current` only after every package matches the sha256 in its database: clients see one complete
upstream state, old or new, never a mix. Snapshots are named by upstream's `lastupdate` (a Unix
timestamp; `<stamp>r2`... when the same state is rebuilt for an AUR change).

## Development

```sh
uv sync                     # both packages + pytest, in one workspace
uv run pytest               # fast tests: fake mirror on localhost -> chunks -> receiver
uv run pytest -m system -s  # manual end-to-end test, below
```

The system test downloads real `core` (~2 GB) in 100M chunks and builds `pfetch` from the AUR in
a downloader container; a mover container carries finished chunks from the write dir to a read
dir, which the receiver container mounts read-only; then pacman in an Arch container installs from
the result. It needs docker and takes a few minutes. `ARCH_MIRROR_TEST_UPSTREAM` picks the mirror,
`ARCH_MIRROR_TEST_DIR` the work dir, `ARCH_MIRROR_TEST_KEEP=1` keeps it.

## Releasing

Both packages are released together, with their version taken from a git tag (hatch-vcs):

```sh
git tag -a v0.1.2 -m v0.1.2 && git push github v0.1.2
```

`.github/workflows/publish.yml` runs the fast tests, builds both packages, checks they came out as
the tag's version, and publishes them to PyPI with trusted publishing (each PyPI project trusts
owner `arch-mirror-krdp`, repository `arch-mirror`, workflow `publish.yml`, environment `pypi`).
Untagged builds get a dev version like `0.1.2.dev3+g1a2b3c4`; builds without git history (the
system test's images) get `0.0.0`.
