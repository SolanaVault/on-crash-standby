#!/bin/bash
# compile.sh standard|fast OUT_DIR    build Firedancer from its official repository, at the commit in versions.env
# Needs git, make, gcc-13 and g++-13. Writes OUT_DIR/firedancer and OUT_DIR/BUILD-INFO.
set -euo pipefail
export TZ=UTC
here=$(cd "$(dirname "$0")" && pwd); . "$here/versions.env"
mode=${1:-}; out=${2:-}
case $mode in standard) commit=$STANDARD_COMMIT patches=$STANDARD_PATCHES ;; fast) commit=$FAST_COMMIT patches=$FAST_PATCHES ;; *) mode= ;; esac
[ -n "$mode" ] && [ -n "$out" ] || { echo "usage: $0 standard|fast OUT_DIR" >&2; exit 2; }
mkdir -p "$out"; out=$(cd "$out" && pwd); src=${OCS_BUILD_DIR:-/tmp/ocs-build}; mkdir "$src" || { echo "$src exists: another build is running, or remove it" >&2; exit 1; }; trap 'rm -rf "$src"' EXIT
git init -q "$src"; cd "$src"
git fetch -q --depth 1 https://github.com/firedancer-io/firedancer.git "$commit"; git checkout -q FETCH_HEAD
[ "$(git rev-parse HEAD)" = "$commit" ] || { echo "got another commit than $commit" >&2; exit 1; }
for p in $patches; do git apply "$here/patches/$p"; echo "applied $p"; done
# Firedancer writes the build time, user, host and directory into the binary. Fix them, so that everybody who builds
# the same mode with the same compiler gets the identical file and can compare the checksum.
shim=$(mktemp -d); trap 'rm -rf "$src" "$shim"' EXIT; when=$(git show -s --format=%cd --date=format-local:'%Y-%m-%d %H:%M:%S +0000' HEAD)
printf '#!/bin/sh\necho "%s"\n' "$when" > "$shim/date"; for c in hostname whoami; do printf '#!/bin/sh\necho ocs\n' > "$shim/$c"; done
chmod +x "$shim"/*; export PATH="$shim:$PATH" USER=ocs LOGNAME=ocs HOSTNAME=ocs TZ=UTC
make -j"${JOBS:-$(nproc)}" MACHINE="$MACHINE" CC=gcc-13 CXX=g++-13 LD=g++-13 firedancer > "$out/build.log" 2>&1 || { tail -20 "$out/build.log" >&2; exit 1; }
install -m 755 build/linux/gcc/*/*/bin/firedancer "$out/firedancer"
{ echo "mode $mode"; echo "source https://github.com/firedancer-io/firedancer commit $commit"
  for p in $patches; do echo "patch $(sha256sum "$here/patches/$p" | cut -d' ' -f1) $p"; done
  echo "compiler $(gcc-13 --version | head -1)"; echo "firedancer $(sha256sum "$out/firedancer" | cut -d' ' -f1)"; } | tee "$out/BUILD-INFO"
