#!/bin/bash
# Turns the regular check of a CRM on and off on this computer, and is what the timer starts every hour.
# (docs/regular-check.md; the check itself is src/gtm_stack/cli/regular_check.py)
#
#   regular_check.sh on|off|run TENANT hubspot|salesforce|csv OUT DB [MAPPING]
#
# on    asks for the keys the check needs, saves them only if the CRM says its key can't change anything, and starts
#       the timer: launchd and Keychain on a Mac, cron and a file only this user can read on Linux
# run   does nothing unless a check is due. When the schedule is gone, or the key turns out to be able to write, it
#       takes the timer and the keys away
# off   takes both away now
#
# A key is never on a command line, where other programs could see it. Works with the bash 3.2 that Macs have.
set -uo pipefail
umask 077

say() { printf '%s\n' "$*"; }
stop() { printf '\nNot done: %s\n' "$*" >&2; exit 1; }

[[ $# -ge 5 ]] || stop "use: regular_check.sh on|off|run TENANT CRM OUT DB [MAPPING]"
do="$1" tenant="$2" crm="$3" out="$4" db="$5" mapping="${6:-}"
[[ "$tenant" =~ ^[a-z0-9][a-z0-9_-]{0,63}$ && "$crm" =~ ^(hubspot|salesforce|csv)$ ]] || stop "bad business or CRM name"
self="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"
root="$(dirname "$(dirname "$self")")"
python="${GTM_PYTHON:-$root/.venv/bin/python}"
name="com.gtm-stack.check.$tenant.$crm"
plist="$HOME/Library/LaunchAgents/$name.plist"
kept="$HOME/.config/gtm-stack/$name.env"
mac=""; [[ "$(uname)" == Darwin ]] && mac=1

check() {
  PYTHONPATH="$root/src" "$python" -P -m gtm_stack.cli.regular_check --tenant "$tenant" --crm "$crm" --out "$out" \
    --db "$db" ${mapping:+--mapping "$mapping"} "$@"
}

# --- the keys ---

save_keys() {  # each name in $names, from the environment
  if [[ -n "$mac" ]]; then
    for n in $names; do
      printf 'add-generic-password -U -s "%s" -a "%s" -w "%s"\n' "$name" "$n" "${!n}" | security -i >/dev/null 2>&1
      [[ "$(kept_key "$n")" == "${!n}" ]] || return 1
    done
  else
    mkdir -p "$(dirname "$kept")" && : > "$kept.new" || return 1
    for n in $names; do printf '%s=%s\n' "$n" "${!n}" >> "$kept.new" || return 1; done
    mv "$kept.new" "$kept"
  fi
}

kept_key() {  # one saved key, or nothing. A Keychain that waits for an answer nobody gives is left after a minute
  if [[ -z "$mac" ]]; then
    [[ -f "$kept" ]] && sed -n "s/^$1=//p" "$kept"
    return
  fi
  security find-generic-password -s "$name" -a "$1" -w 2>/dev/null &
  local asking=$!
  ( sleep "${GTM_KEYCHAIN_WAIT:-60}"; kill "$asking" ) >/dev/null 2>&1 &
  local watching=$!
  wait "$asking" 2>/dev/null
  kill "$watching" 2>/dev/null
  wait "$watching" 2>/dev/null
}

forget_keys() {
  if [[ -n "$mac" ]]; then
    while security delete-generic-password -s "$name" >/dev/null 2>&1; do :; done
  fi
  rm -f "$kept" "$kept.new"
}

# --- the timer ---

xml() { printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }

others() {  # this user's other cron lines. A list that can't be read is never written over
  local listed problem
  problem="$(mktemp)"
  if ! listed="$(crontab -l 2>"$problem")" && ! grep -qi 'no crontab' "$problem"; then
    rm -f "$problem"
    return 1
  fi
  rm -f "$problem"
  printf '%s' "$listed" | grep -vF "# $name" || true
}

start_timer() {
  mkdir -p "$out/regular-check" || return 1
  if [[ -n "$mac" ]]; then
    mkdir -p "$(dirname "$plist")" || return 1
    {
      printf '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
      printf '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n<plist version="1.0"><dict>\n'
      printf '  <key>Label</key><string>%s</string>\n  <key>ProgramArguments</key><array>\n' "$name"
      for part in /usr/bin/env "GTM_PYTHON=$python" /bin/bash "$self" run "$tenant" "$crm" "$out" "$db" "$mapping"; do
        printf '    <string>%s</string>\n' "$(xml "$part")"
      done
      printf '  </array>\n  <key>StartInterval</key><integer>3600</integer>\n  <key>RunAtLoad</key><true/>\n'
      printf '  <key>StandardOutPath</key><string>%s</string>\n' "$(xml "$out/regular-check/log.txt")"
      printf '  <key>StandardErrorPath</key><string>%s</string>\n</dict></plist>\n' "$(xml "$out/regular-check/log.txt")"
    } > "$plist" || return 1
    launchctl bootout "gui/$UID/$name" >/dev/null 2>&1
    for _ in 1 2 3 4 5; do  # the old one can take a moment to go
      launchctl bootstrap "gui/$UID" "$plist" >/dev/null 2>&1 && return 0
      sleep "${GTM_TIMER_WAIT:-1}"
    done
    return 1
  fi
  command -v crontab >/dev/null || return 1
  local line lines
  line="$(printf '%q ' /usr/bin/env "GTM_PYTHON=$python" /bin/bash "$self" run "$tenant" "$crm" "$out" "$db" "$mapping")"
  line="$line >> $(printf '%q' "$out/regular-check/log.txt") 2>&1"
  lines="$(others)" || return 1
  # In a cron line % ends the command unless it is escaped.
  printf '%s\n' ${lines:+"$lines"} "7 * * * * ${line//%/\\%} # $name" | crontab -
}

stop_timer() {  # last: on a Mac this ends the very program that asks, when the timer started it
  if [[ -n "$mac" ]]; then
    rm -f "$plist"
    launchctl bootout "gui/$UID/$name" >/dev/null 2>&1
  elif command -v crontab >/dev/null; then
    local lines
    lines="$(others)" && printf '%s' "$lines${lines:+$'\n'}" | crontab -
  fi
  return 0
}

case "$do" in
  on)
    needs="$(check --needs)"
    case $? in 0) ;; 3) stop "set the regular check up first, in GTM Stack." ;; *) stop "$needs" ;; esac
    names=""
    [[ -z "$needs" ]] || say "GTM Stack needs these to check by itself. What you paste doesn't show."
    while IFS=$'\t' read -r n label <&3; do
      [[ -n "$n" ]] || continue
      value=""
      read -rs -p "$label: " value || true
      say ""
      value="${value#"${value%%[![:space:]]*}"}" value="${value%"${value##*[![:space:]]}"}"
      [[ "$value" =~ ^[A-Za-z0-9._~+/=:@!-]+$ ]] || stop "that doesn't look like a key. Nothing was saved."
      export "$n=$value"
      names="$names $n"
    done 3<<<"$needs"
    say "Asking what the key may do."
    check --check-key || stop "the key was not saved, and the regular check is not on."
    if ! save_keys; then
      forget_keys
      stop "the keys could not be saved on this computer, so the regular check is not on."
    fi
    if ! start_timer; then
      forget_keys
      stop_timer
      stop "the timer could not be started, so the regular check is not on. Nothing was kept."
    fi
    say ""
    say "The regular check is on. If one is due it starts within an hour. You can close this window."
    say "To turn it off, open GTM Stack and choose Regular check."
    ;;
  off)
    check --off || say "The schedule could not be removed. The timer and the keys are."
    forget_keys
    stop_timer
    say "The regular check is off, and its keys are gone from this computer. Cancel the key in your CRM too."
    ;;
  run)
    [[ -d "$out" ]] || exit 1  # a disk that isn't there now is no reason to forget anything
    check --due
    case $? in 0) ;; 2) exit 0 ;; 3) forget_keys; stop_timer; exit 0 ;; *) exit 1 ;; esac
    needs="$(check --needs)" || needs=""  # the check then says what is missing
    while IFS=$'\t' read -r n _ <&3; do
      [[ -z "$n" ]] || export "$n=$(kept_key "$n")"
    done 3<<<"$needs"
    export GTM_SENDING_MODE="${GTM_SENDING_MODE:-live}"  # the summary goes to the business's own people only
    [[ -z "$mac" ]] || caffeinate -i -w $$ >/dev/null 2>&1 &  # don't fall asleep half-way
    check --run
    code=$?
    if [[ $code == 4 ]]; then
      forget_keys
      stop_timer
    fi
    exit "$code"
    ;;
  *) stop "use on, off or run" ;;
esac
