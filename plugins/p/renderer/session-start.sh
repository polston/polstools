#!/usr/bin/env sh
neutral=''
if [ "${1-}" = --harness ] && [ "${2-}" = antigravity ]; then neutral='{}'; fi
dir=${0%/*}
if [ "$#" -eq 4 ] && [ "$1" = --harness ] && [ "$3" = --installation-key ] && [ -r "$dir/python.pin" ]; then
  pin=''
  IFS= read -r pin < "$dir/python.pin" || :
  if [ "$pin" != '__POLSTOOLS_PIN__' ]; then printf '%s' "$neutral"; exit 0; fi
  case "$pin" in
    /*) if [ -x "$pin" ] && [ -f "$dir/setup.pyz" ]; then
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
