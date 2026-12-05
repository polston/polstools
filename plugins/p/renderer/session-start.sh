#!/usr/bin/env sh
neutral=''
if [ "${1-}" = --harness ] && [ "${2-}" = antigravity ]; then neutral='{}'; fi
dir=${0%/*}
external_directory() {
  # Registration uses canonical absolute paths for the bundle and interpreter.
  physical=$(CDPATH='' cd -P -- "$1" && pwd -P) || return 1
  [ "$physical" = "$1" ] || return 1
  while :; do
    case $physical in */.[gG][iI][tT]) return 1 ;; esac
    [ ! -e "$physical/.git" ] && [ ! -L "$physical/.git" ] || return 1
    if [ -f "$physical/HEAD" ] && { [ -d "$physical/objects" ] || [ -f "$physical/commondir" ]; }; then
      return 1
    fi
    [ "$physical" != / ] || return 0
    physical=${physical%/*}
    physical=${physical:-/}
  done
}
if [ "$#" -eq 4 ] && [ "$1" = --harness ] && [ "$3" = --installation-key ] &&
   [ ! -L "$dir/setup.pyz" ] && external_directory "$dir" 2>/dev/null && [ -r "$dir/python.pin" ]; then
  pin=''
  IFS= read -r pin < "$dir/python.pin" || :
  if [ "$pin" != '__POLSTOOLS_PIN__' ]; then printf '%s' "$neutral"; exit 0; fi
  case "$pin" in
    /*) parent=${pin%/*}
        if [ ! -L "$pin" ] && external_directory "${parent:-/}" 2>/dev/null &&
           [ -x "$pin" ] && [ -f "$dir/setup.pyz" ]; then
          # GNU timeout leads the process group. Keep the worker in that group
          # so an outer timeout also terminates descendants during startup.
          # Reap the same group after success to close any remaining pipes.
          if out=$(
            exec 3<&0
            /usr/bin/timeout -s KILL 1.9 "$pin" -I -S -B "$dir/setup.pyz" supervise "$@" <&3 3<&- &
            group=$!
            status=0
            wait "$group" || status=$?
            kill -KILL "-$group" 2>/dev/null || :
            exit "$status"
          ) 2>/dev/null; then
            printf '%s' "$out"
            exit 0
          fi
        fi ;;
  esac
fi
printf '%s' "$neutral"
exit 0
