#!/bin/sh
neutral=''
if [ "${1-}" = --harness ] && [ "${2-}" = antigravity ]; then neutral='{}'; fi

if [ "$#" -eq 4 ] && [ "$1" = --harness ] && [ "$3" = --installation-key ]; then
  # Keep path checks, pin reads, interpreter startup and descendants under
  # the same deadline. Reap the group after success to close inherited pipes.
  if out=$(
    exec 3<&0
    '__POLSTOOLS_TIMEOUT__' -s KILL 1.9 /bin/sh -c '
      dir=$1
      expected=$2
      realpath_tool=$3
      git_tool=$4
      env_tool=$5
      shift 5
      external_directory() {
        physical=$("$realpath_tool" -e -- "$1") || return 1
        [ "$physical" = "$1" ] || return 1
        cursor=$physical
        while :; do
          case $cursor in */.[gG][iI][tT]) return 1 ;; esac
          [ ! -e "$cursor/.git" ] && [ ! -L "$cursor/.git" ] || return 1
          if [ -f "$cursor/HEAD" ] && { [ -d "$cursor/objects" ] || [ -f "$cursor/commondir" ]; }; then
            return 1
          fi
          [ "$cursor" != / ] || break
          cursor=${cursor%/*}
          cursor=${cursor:-/}
        done
        status=0
        answer=$("$env_tool" -i LC_ALL=C GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null \
          GIT_OPTIONAL_LOCKS=0 GIT_DISCOVERY_ACROSS_FILESYSTEM=1 \
          "$git_tool" -C "$physical" rev-parse --git-dir 2>&1) || status=$?
        [ "$status" -eq 128 ] || return 1
        case $answer in "fatal: not a git repository (or any"*) return 0 ;; *) return 1 ;; esac
      }
      external_directory "$dir" && [ -f "$dir/setup.pyz" ] && [ ! -L "$dir/setup.pyz" ] &&
        [ -f "$dir/python.pin" ] && [ ! -L "$dir/python.pin" ] && [ -r "$dir/python.pin" ] || exit 1
      pin=""
      IFS= read -r pin < "$dir/python.pin" || :
      [ "$pin" = "$expected" ] && [ ! -L "$pin" ] && [ -f "$pin" ] && [ -x "$pin" ] || exit 1
      parent=${pin%/*}
      external_directory "${parent:-/}" || exit 1
      exec "$pin" -I -S -B "$dir/setup.pyz" supervise "$@"
    ' sh "${0%/*}" '__POLSTOOLS_PIN__' '__POLSTOOLS_REALPATH__' '__POLSTOOLS_GIT__' \
      '__POLSTOOLS_ENV__' "$@" <&3 3<&- &
    group=$!
    status=0
    wait "$group" || status=$?
    kill -KILL "-$group" 2>/dev/null || :
    exit "$status"
  ) 2>/dev/null; then
    printf '%s' "$out"
    exit 0
  fi
fi
printf '%s' "$neutral"
exit 0
