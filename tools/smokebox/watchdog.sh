#!/usr/bin/env bash
# Idle watchdog, started by onstart.sh. Every SMOKEBOX_WATCHDOG_INTERVAL
# seconds (60): when no VODKA process or lane run is alive and the idle
# marker (/run/last_job, touched by lanes.py after every job and by
# onstart.sh at boot) is older than SMOKEBOX_IDLE_MINUTES (20), stop this
# instance with Vast's per-instance key. Stop, never destroy: the disk, the
# game image and the caches stay for the next `box up`.
#
# Usage: watchdog.sh [--once]   (--once checks a single time, for tests)
set -uo pipefail

env_file=${SMOKEBOX_ENV_FILE:-/etc/smokebox.env}
# shellcheck source=/dev/null
if [[ -r $env_file ]]; then source "$env_file"; fi

interval=${SMOKEBOX_WATCHDOG_INTERVAL:-60}
idle_minutes=${SMOKEBOX_IDLE_MINUTES:-20}
last_job=${SMOKEBOX_LAST_JOB:-/run/last_job}
# vodka.exe under Wine/Proton keeps its name in the command line. Match a
# lane run only as Python running lanes.py, so an editor or a shell that
# mentions the file does not keep the box up.
busy_pattern=${SMOKEBOX_BUSY_PATTERN:-'vodka\.exe|python[0-9.]* ([^ ]*/)?lanes\.py( |$)'}
once=0
[[ ${1:-} == --once ]] && once=1

say() { printf '[watchdog %s] %s\n' "$(date -u +%FT%TZ)" "$*"; }

busy() { pgrep -f -- "$busy_pattern" >/dev/null 2>&1; }

idle_seconds() {
    # A missing marker starts the idle clock now rather than stopping at once.
    [[ -e $last_job ]] || touch -- "$last_job"
    echo $(($(date +%s) - $(stat -c %Y -- "$last_job")))
}

stop_box() {
    if [[ -z ${CONTAINER_ID:-} || -z ${CONTAINER_API_KEY:-} ]]; then
        say 'idle, but CONTAINER_ID or CONTAINER_API_KEY is unset: cannot stop this box'
        return 1
    fi
    say "idle for $1 s: stopping instance $CONTAINER_ID"
    vastai stop instance "$CONTAINER_ID" --api-key "$CONTAINER_API_KEY"
}

say "watching $last_job: stop after ${idle_minutes} min idle, check every ${interval} s"
while :; do
    pause=$interval
    if busy; then
        :
    else
        idle=$(idle_seconds)
        if ((idle >= idle_minutes * 60)); then
            # The stop takes effect within a minute or two. Wait before
            # trying again so a slow stop is not sent repeatedly.
            if stop_box "$idle"; then pause=$((interval * 5)); fi
        fi
    fi
    ((once)) && exit 0
    sleep "$pause"
done
