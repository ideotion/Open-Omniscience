#!/usr/bin/env bash
#
# Open Omniscience: may scripts/launch.sh use this settings file (oo.env)?
# Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
#
# Prints "ok" when the file runs to its end in this shell of its own and every place it names (where the app's data is) and its
# Tor or proxy setting come out as they were meant. "OO_DATA_DIR=/x" without export, "OO_DATA_DIR = /x" and "expor OO_DATA_DIR=/x" give the app nothing; "/my drive"
# without quotes is cut at the space; a Windows line end or two missing quotes put a control character in the name. For the last
# three, a place that is there under the wrong name is somebody's library by now: it stays in use.
#
# Usage: bash oo_env_check.sh FILE   (bash 3.2, as on macOS)

_oo_file="$1"
"$BASH" -n "$_oo_file" 2>/dev/null || exit 1
set -u  # as in the launcher: "/drive/$NAME" is another folder when NAME is not set (a start from an icon has fewer names than a terminal)
# shellcheck disable=SC1090
. "$_oo_file" >/dev/null 2>&1 </dev/null
set +euo pipefail  # options the file switched on are not this check's: with pipefail every name below would count as not there
export LC_ALL=C
before="(^|[^A-Za-z0-9_#])"
for name in OO_DATA_DIR OO_DATA_VOLUME_ID DATABASE_URL OO_COLUMNAR_DIR XDG_DATA_HOME OO_FETCH_MODE OO_HTTP_PROXY OO_HTTP_PROXIES \
    HTTPS_PROXY HTTP_PROXY ALL_PROXY https_proxy http_proxy all_proxy; do
    # only a line that gives the name a value counts: not one that reads it, unsets it, empties it, or holds it in a longer name
    empty="$before$name=((\"\"|'')([[:blank:];]|\$)|[[:blank:]]+[A-Za-z_][A-Za-z0-9_]*=|[[:blank:]]*(#.*)?\$)"
    # (the second pattern: the "=" itself is missing, "export OO_DATA_DIR /x" or "OO_DATA_DIR: /x")
    {
        grep -E "^([^#]*[^A-Za-z0-9_#])?$name[[:space:]]*=" "$_oo_file" | grep -Ev "$empty"
        grep -E "^[[:space:]]*(export[[:space:]]+)?$name[[:space:]:]+[^[:space:]:=#;&|]" "$_oo_file"
    } 2>/dev/null | grep -q . || continue
    # shellcheck disable=SC2016
    value="$("$BASH" -c 'printf %s "${!1:-}"' _ "$name")"   # what a program started from here would get
    [ -n "$value" ] || exit 1
    case "$name=$value" in (OO_FETCH_MODE=transparent|OO_FETCH_MODE=protected) ;; (OO_FETCH_MODE=*) exit 1 ;; esac   # the app would ignore it
    odd=0
    case "$value" in (*[[:cntrl:]]*) odd=1 ;; esac
    cut="^([^#]*[^A-Za-z0-9_#])?$name=[^\"'\\;&|[:space:]]+[[:blank:]]+[^#;&|<>=[:space:]]+([[:space:]]|\$)"
    if grep -Eq "$cut" "$_oo_file"; then odd=1; fi
    if [ "$odd" = 1 ] && [ ! -e "${value#sqlite:///}" ]; then exit 1; fi
done
printf ok
