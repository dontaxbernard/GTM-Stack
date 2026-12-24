#!/bin/bash
# Installs or updates GTM Stack on a business's own Mac or Linux computer. Double-click it.
#
# It lives in the customer package that packaging/build.sh makes, next to a "files" folder. It checks the computer and
# the package, builds the new copy completely, and only then swaps it in. Records and answers live in their own folder,
# so an update never touches them. It asks for no password and no CRM key, and never uses sudo.
#   GTM_HOME     where to install (default ~/gtm)
#   GTM_BUSINESS the business's name, instead of asking for it
set -euo pipefail
umask 077

say() { printf '%s\n' "$*"; }
stop() { printf '\nNot installed yet. %s\n' "$*" >&2; exit 1; }

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
files="$here/files"
home="${GTM_HOME:-$HOME/gtm}"
app="$home/gtm-stack"
data="$home/gtm-stack-data"
log="$home/gtm-stack-install.log"
system="$(uname -s)"

say "Installing GTM Stack. This takes a few minutes, and nothing in your CRM changes."

# 1. The computer
case "$system" in
  Darwin)
    # An answer it can't read counts as off.
    [[ "$(fdesetup status 2>/dev/null || true)" == *"FileVault is On"* ]] || stop "This Mac's disk isn't encrypted, and your customer records will be kept on it. Turn on FileVault in System Settings, Privacy & Security. Then open this file again." ;;
  Linux) say "Please check that this computer's disk is encrypted (LUKS): this file can't check it for you." ;;
  *) stop "GTM Stack runs on a Mac or Linux computer only." ;;
esac

# 2. The package: complete, and exactly what was built
for name in stack.tar.gz version SHA256SUMS; do
  [[ -f "$files/$name" ]] || stop "Part of the package is missing ($name). Unzip the whole download, then open this file from the unzipped folder."
done
if command -v shasum >/dev/null; then sum=(shasum -a 256); else sum=(sha256sum); fi
(cd "$files" && "${sum[@]}" -c SHA256SUMS >/dev/null 2>&1) || stop "The package was damaged on the way here. Download it again."
version="$(cat "$files/version")"

# 3. Python. The versions CI tests come first; python.org and Homebrew put them where a double-click may not look.
# shortcut: names up to python3.15, add the next one when it is released.
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin"
python=""
for name in python3.13 python3.12 python3.11 python3.14 python3.15 python3; do
  if command -v "$name" >/dev/null && "$name" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
    python="$(command -v "$name")"
    break
  fi
done
if [[ -z "$python" ]]; then
  [[ "$system" != Darwin ]] || open "https://www.python.org/downloads/macos/" || true
  stop "It needs Python 3.13, a free program from python.org. Get the macOS installer for Python 3.13 from https://www.python.org/downloads/macos/ (on Linux, install python3.13 the usual way). Then open this file again."
fi
if [[ "$system" == Darwin ]]; then
  # python.org's Python can't check a secure connection until its own certificate step has run once.
  trusts() { "$python" -c 'import ssl, sys; sys.exit(not ssl.create_default_context().cert_store_stats()["x509_ca"])' 2>/dev/null; }
  if ! trusts; then
    step="/Applications/Python $("$python" -c 'import sys; print("%d.%d" % sys.version_info[:2])')/Install Certificates.command"
    [[ ! -x "$step" ]] || "$step" >/dev/null 2>&1 || true
    trusts || stop "Python can't make secure connections yet. In Applications, open the Python folder and double-click Install Certificates. Then open this file again."
  fi
fi

# 4. What is already here
[[ ! -e "$app/.git" ]] || stop "$app is a developer's copy. Move it to another place, then open this file again."
[[ ! -d "$app/out" || -L "$app/out" ]] || stop "$app was installed by hand and holds records in $app/out. Ask us to move them first, so none are lost."
if ps -A -ww -o args= | grep -F -- "$data/" | grep 'gtm_stack\.' >/dev/null; then
  stop "GTM Stack is open. Press Close on its page, then open this file again."
fi

# 5. The business's short name, asked once
mkdir -p "$data" || stop "This account can't write to $home."
chmod 700 "$data"
business=""
[[ ! -f "$data/business" ]] || business="$(cat "$data/business")"
if [[ -z "$business" ]]; then
  typed="${GTM_BUSINESS:-}"
  if [[ -z "$typed" ]]; then
    printf '\nWhat is your business called? '
    read -r typed || true
  fi
  # "Alder Labs, Inc." becomes alder-labs-inc
  business="$(printf '%s' "$typed" | LC_ALL=C tr '[:upper:]' '[:lower:]' | LC_ALL=C tr -cs 'a-z0-9' '-' | sed 's/^-*//' | cut -c1-40 | sed 's/-*$//')"
fi
[[ "$business" =~ ^[a-z0-9][a-z0-9_-]{0,63}$ ]] || stop "It needs your business's name, with letters from a to z or numbers. Open this file again and type it."

# 6. Build the new copy beside the old one
new="$(mktemp -d "$home/.gtm-stack.XXXXXX")"
trap 'rm -rf "${new:?}"' EXIT
say "Copying it and getting its parts (this needs the internet)."
: > "$log"
{
  tar -xzf "$files/stack.tar.gz" -C "$new" &&
  "$python" -m venv "$new/.venv" &&
  "$new/.venv/bin/python" -m pip install --disable-pip-version-check --require-hashes --no-deps -r "$new/engine/requirements.txt" &&
  "$new/.venv/bin/python" -m pip install --disable-pip-version-check --no-deps --no-index "$new"/engine/*.whl &&
  ln -s ../gtm-stack-data "$new/out"
} >>"$log" 2>&1 || stop "Something didn't download or copy. Nothing you had was changed. Check the internet connection, then open this file again. If it happens twice, send us this file: $log"
(cd "$new" && PYTHONPATH=src .venv/bin/python -P -c 'import gtm_stack.cli.page, gtm_stack.data.engine_link') >>"$log" 2>&1 \
  || stop "The new copy doesn't start on this computer. Nothing you had was changed. Send us this file: $log"

# 7. Swap it in. After a stop between two moves the old copy is still there as .previous, and running this again finishes.
if [[ -e "$app" && "$(cat "$app/version" 2>/dev/null || true)" == "$version" ]]; then
  mv "$app" "$new.replaced"  # the same version again: .previous stays the version before it
  mv "$new" "$app"
  rm -rf "${new:?}.replaced"
else
  if [[ -e "$app" ]]; then
    rm -rf "${app:?}.previous"
    mv "$app" "$app.previous"
  fi
  mv "$new" "$app"
fi
trap - EXIT
printf '%s\n' "$business" > "$data/business.new"
mv "$data/business.new" "$data/business"

# 8. Something to double-click
place="$HOME/Desktop"
[[ -d "$place" ]] || place="$home"
opener="$place/GTM Stack.command"
if [[ -e "$opener" ]] && ! grep -qF "gtm_stack.cli.page --tenant $business " "$opener" 2>/dev/null; then
  opener="$home/GTM Stack.command"  # someone else's file has that name: leave it alone
fi
draft="$(mktemp -d "$home/.gtm-stack.XXXXXX")"
trap 'rm -rf "${draft:?}"' EXIT
(cd "$app" && PYTHONPATH=src .venv/bin/python -P -m gtm_stack.cli.page --tenant "$business" --launcher "$draft/open") >>"$log" 2>&1 \
  && mv -f "$draft/open" "$opener" \
  || stop "GTM Stack is in place, but the file that opens it couldn't be made. Open this file again. If it happens twice, send us this file: $log"

say ""
say "GTM Stack is installed (version $version)."
say "To open it, double-click \"GTM Stack\" in $(dirname "$opener")."
say "Your records will be kept in $data, on this computer only."
say "You can close this window."
