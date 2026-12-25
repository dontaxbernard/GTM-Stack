#!/bin/bash
# Makes the customer package: one zip with one file to open. Run it from a clean checkout of a released commit.
#   packaging/build.sh <engine checkout> [folder for the zip, default dist]
# Everything comes from commits, never from the working folder: this repository's HEAD, and the engine at the commit the
# Makefile pins. The customer needs no GitHub, git or make.
set -euo pipefail

stop() { printf 'package: %s\n' "$*" >&2; exit 1; }

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
engine="${1:-}"
[[ -n "$engine" ]] || stop "name the engine checkout: packaging/build.sh ../gtm-platform"
out="${2:-$root/dist}"
python="${PYTHON:-python3}"
pin="$(sed -n 's/^ENGINE_COMMIT := \([0-9a-f]\{40\}\)$/\1/p' "$root/Makefile")"
[[ -n "$pin" ]] || stop "the Makefile has no engine commit"
git -C "$engine" cat-file -e "$pin^{commit}" 2>/dev/null || stop "$engine doesn't have the pinned engine commit $pin: fetch it first"
[[ -z "$(git -C "$root" status --porcelain)" ]] || stop "this checkout has changes that aren't committed, and they would be left out"

number="$("$python" -c 'import sys, tomllib; print(tomllib.load(open(sys.argv[1], "rb"))["project"]["version"])' "$root/pyproject.toml")"
version="$number+$(TZ=UTC git -C "$root" log -1 --date=format-local:%Y%m%d --format=%cd).$(git -C "$root" rev-parse HEAD | cut -c1-7)"

work="$(mktemp -d)"
trap 'rm -rf "${work:?}"' EXIT
box="$work/GTM Stack setup"
mkdir -p "$box/files" "$work/stack/engine" "$work/engine" "$out"

# What the customer runs, not how it is made: no tests, design notes or CI. Nor our own list of who to
# contact first (docs/triggers.md); its rules in outbound/triggers.py stay, since erase and offboard read them.
git -C "$root" archive HEAD LICENSE README.md SECURITY.md Makefile pyproject.toml requirements.txt docs fixtures scripts src \
  ':(exclude)docs/designs' ':(exclude)docs/triggers.md' ':(exclude)src/gtm_stack/cli/triggers.py' | tar -x -C "$work/stack"
git -C "$engine" archive "$pin" | tar -x -C "$work/engine"
# shortcut: pip fetches the newest setuptools to build the engine's wheel, here and never at the customer; pin it when
# the engine repository pins its own build tools.
"$python" -m pip wheel --quiet --disable-pip-version-check --no-deps --wheel-dir "$work/stack/engine" "$work/engine"
cp "$work/engine/requirements-runtime.txt" "$work/stack/engine/requirements.txt"
printf '%s\n' "$version" | tee "$work/stack/version" > "$box/files/version"
tar -czf "$box/files/stack.tar.gz" -C "$work/stack" .

git -C "$root" show HEAD:packaging/install.command > "$box/Install GTM Stack.command"
chmod 755 "$box/Install GTM Stack.command"
git -C "$root" show HEAD:packaging/START-HERE.txt > "$box/START HERE.txt"
if command -v shasum >/dev/null; then sum=(shasum -a 256); else sum=(sha256sum); fi
(cd "$box/files" && "${sum[@]}" stack.tar.gz version > SHA256SUMS)

name="GTM-Stack-setup-$version.zip"
"$python" -c 'import shutil, sys; shutil.make_archive(sys.argv[1], "zip", sys.argv[2], "GTM Stack setup")' "$work/package" "$work"
mv -f "$work/package.zip" "$out/$name"
(cd "$out" && "${sum[@]}" "$name" > "$name.sha256")
printf '%s\n' "$out/$name"
