#!/bin/bash
# End-to-end test against a fake mirror served on localhost: small-disk shipping, apply in random
# order, an incremental update, full-mode sync, the hash cache, and export/apply. No docker, no AUR.
#   tests/test.sh
set -euo pipefail
export LC_ALL=C
AM=$(realpath "$(dirname "$0")/../arch-mirror")
W=$(mktemp -d); trap 'kill $srv 2>/dev/null; rm -rf "$W"' EXIT
M=$W/mirror; port=$((20000 + RANDOM % 20000))
fail() { echo "FAIL: $*" >&2; exit 1; }

pkg() {  # REPO NAME VERSION KB: a fake package (random bytes), its .sig, and its db entry
  local d=$M/$1/os/x86_64 f=$2-$3-x86_64.pkg.tar.zst
  mkdir -p "$d" "$W/db-$1/$2-$3"
  rm -f "$d/$2"-*.pkg.tar.zst "$d/$2"-*.sig; rm -rf "$W/db-$1/$2"-*; mkdir -p "$W/db-$1/$2-$3"
  head -c "$(( $4 * 1024 ))" /dev/urandom > "$d/$f"; echo sig > "$d/$f.sig"
  printf '%%FILENAME%%\n%s\n\n%%NAME%%\n%s\n\n%%VERSION%%\n%s\n\n%%CSIZE%%\n%s\n\n%%SHA256SUM%%\n%s\n\n' \
    "$f" "$2" "$3" "$(stat -c %s "$d/$f")" "$(sha256sum < "$d/$f" | cut -c1-64)" > "$W/db-$1/$2-$3/desc"
}
db() {  # REPO STAMP: write the repo db (and a files db), and lastupdate
  tar -czf "$M/$1/os/x86_64/$1.db" -C "$W/db-$1" .
  cp "$M/$1/os/x86_64/$1.db" "$M/$1/os/x86_64/$1.files"
  echo "$2" > "$M/lastupdate"
}
for i in 1 2 3 4 5 6; do pkg core c$i 1.0-1 120; pkg extra e$i 2.0-1 90; done
db core 1000; db extra 1000
(cd "$M" && exec python3 -m http.server "$port" --bind 127.0.0.1 >/dev/null 2>&1) & srv=$!
for _ in $(seq 50); do curl -fs "http://127.0.0.1:$port/lastupdate" >/dev/null && break; sleep 0.1; done

: > "$W/aur"
env_common=(ARCH_MIRROR_CONF=/dev/null UPSTREAMS="http://127.0.0.1:$port/" REPOS="core extra" AUR_LIST="$W/aur" CHUNK_MAGIC=TST1)
send() { env "${env_common[@]}" ROOT="$W/send" OUTBOX="$W/out" CHUNK_LIMIT=300K "$AM" "$@"; }
recv() { env "${env_common[@]}" ROOT="$W/recv" "$AM" "$@"; }
mkdir -p "$W/out"

echo "== small-disk sync"
send sync
n=$(ls "$W/out" | wc -l); [ "$n" -ge 3 ] || fail "expected several chunks, got $n"
for f in "$W/out"/*.amc; do [ "$(head -c 4 "$f")" = TST1 ] || fail "$f lacks the magic"; done
for f in "$W/out"/*.amc; do [ "$(stat -c %s "$f")" -lt $((300 * 1024 + 140 * 1024)) ] || fail "$f over the limit"; done
[ "$(wc -l < "$W/send/moved.db")" -eq 12 ] || fail "moved.db should list 12 packages"
out=$(send sync 2>&1); grep -q 'already at upstream state 1000' <<< "$out" || fail "second sync should be a no-op"

echo "== apply, shuffled"
recv apply $(ls "$W/out"/*.amc | shuf)
[ "$(recv status | sed -n 's/^current: \([^ ]*\).*/\1/p')" = 1000 ] || fail "receiver not at 1000"
[ -f "$W/recv/current/core/os/x86_64/c1-1.0-1-x86_64.pkg.tar.zst.sig" ] || fail "sig missing"

echo "== incremental: one new version"
pkg core c2 1.1-1 120; db core 1001; db extra 1001
mkdir -p "$W/out2"; mv "$W/out"/* "$W/out2/" 2>/dev/null || true
send sync
new=$(cat "$W/out"/*.amc | tail -c +5 | tar -t | grep -c 'pkg.tar.zst$' || true)
[ "$new" -eq 1 ] || fail "expected 1 package shipped, got $new"
recv apply "$W/out"/*.amc
[ -f "$W/recv/current/core/os/x86_64/c2-1.1-1-x86_64.pkg.tar.zst" ] || fail "new version missing"
[ ! -e "$W/recv/current/core/os/x86_64/c2-1.0-1-x86_64.pkg.tar.zst" ] || fail "old version kept"

echo "== interrupted run resumes without refetching"
pkg core c3 1.1-1 120; pkg core c4 1.1-1 120; db core 1004; db extra 1004
mv "$M/core/os/x86_64/c4-1.1-1-x86_64.pkg.tar.zst" "$W/held"   # 404 until put back
rm -f "$W/out"/*
send sync >/dev/null 2>&1 && fail "sync should fail while a file is missing"
[ -z "$(ls "$W/out")" ] || [ "$(ls "$W/out" | wc -l)" -ge 1 ]
mv "$W/held" "$M/core/os/x86_64/c4-1.1-1-x86_64.pkg.tar.zst"
out=$(send sync 2>&1)
grep -q 'pass 1: 1 packages to move' <<< "$out" || fail "rerun should move only the missing package: $out"
recv apply "$W/out"/*.amc
[ -f "$W/recv/current/core/os/x86_64/c3-1.1-1-x86_64.pkg.tar.zst" ] || fail "c3 lost across the interruption"
[ -f "$W/recv/current/core/os/x86_64/c4-1.1-1-x86_64.pkg.tar.zst" ] || fail "c4 missing"

echo "== tampered chunk is rejected"
f=$(ls "$W/out2"/*.amc | head -1); cp "$f" "$W/bad.amc"
printf 'X' | dd of="$W/bad.amc" bs=1 seek=$(( $(stat -c %s "$W/bad.amc") / 2 )) conv=notrunc 2>/dev/null
if recv apply "$W/bad.amc" 2>/dev/null; then fail "tampered chunk accepted"; fi
printf 'NOPE' | dd of="$W/bad.amc" bs=1 conv=notrunc 2>/dev/null
out=$(recv apply "$W/bad.amc" 2>&1 || true); grep -q 'not a chunk' <<< "$out" || fail "bad magic not reported"

echo "== full mode + hash cache"
full() { env "${env_common[@]}" ROOT="$W/full" "$AM" "$@"; }
full sync
[ "$(full status | sed -n 's/^current: \([^ ]*\).*/\1/p')" = 1004 ] || fail "full mode not at 1004"
pkg extra e3 2.1-1 90; db extra 1005; db core 1005
# sha256sum on PATH that logs what it reads: unchanged files must come from the cache
mkdir -p "$W/bin"; printf '#!/bin/sh\nprintf "%%s\\n" "$@" >> "%s/hashed"\nexec %s "$@"\n' "$W" "$(command -v sha256sum)" > "$W/bin/sha256sum"
chmod +x "$W/bin/sha256sum"; : > "$W/hashed"
PATH=$W/bin:$PATH full sync
grep -q 'e3-2.1-1-x86_64.pkg.tar.zst$' "$W/hashed" || fail "new file not hashed"
! grep -q 'c1-1.0-1' "$W/hashed" || fail "unchanged file hashed again"
echo "   hashed: $(grep -c pkg.tar.zst "$W/hashed") file(s), all new"
[ -f "$W/full/current/extra/os/x86_64/e3-2.1-1-x86_64.pkg.tar.zst" ] || fail "full mode missed the update"

echo "== export full -> apply"
mkdir -p "$W/exp"
full export full "$W/exp"
env "${env_common[@]}" ROOT="$W/recv2" "$AM" apply "$W/exp"/*.amc
diff <(cd "$W/full/current" && find . -type f ! -name .aur-state | sort) \
     <(cd "$W/recv2/current" && find . -type f ! -name .aur-state | sort) || fail "export/apply tree differs"
echo "== export delta"
pkg core c5 1.1-1 120; db core 1006; db extra 1006
base=$(full status | sed -n 's/^current: \([^ ]*\).*/\1/p')
full sync; rm -rf "$W/exp"/*
full export "$base" "$W/exp"
n=$(cat "$W/exp"/*.amc | tail -c +5 | tar -t | grep -c 'pkg.tar.zst$' || true)
[ "$n" -eq 1 ] || fail "delta should carry 1 package, got $n"
env "${env_common[@]}" ROOT="$W/recv2" "$AM" apply "$W/exp"/*.amc
[ -f "$W/recv2/current/core/os/x86_64/c5-1.1-1-x86_64.pkg.tar.zst" ] || fail "delta not applied"
echo PASS
