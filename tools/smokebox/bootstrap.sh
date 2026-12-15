#!/usr/bin/env bash
# Vast onstart entry point. `box.py up` passes this file as the instance's
# onstart script when it creates a box. It stays small: it fetches the
# smokebox tools once, then runs onstart.sh, which does the real work.
#
# On a restart (stop/start keeps the container disk) the tools are already
# on disk and nothing is downloaded. Set SMOKEBOX_TOOLS_REFRESH=1 to re-fetch.
set -euo pipefail

tools=${SMOKEBOX_TOOLS_DIR:-/opt/smokebox}
ref=${SMOKEBOX_TOOLS_REF:-main}
url=${SMOKEBOX_TOOLS_URL:-https://codeload.github.com/NateWeav/vodka/tar.gz/$ref}

# Vast only exports instance variables to this script. Keep them for later
# shells (ssh, a restarted watchdog), minus secrets only needed right now:
# the Tailscale key and the game image URL. CONTAINER_API_KEY is Vast's
# per-instance key and is already in this container's environment.
env_file=${SMOKEBOX_ENV_FILE:-/etc/smokebox.env}
(
    umask 077
    for name in $(compgen -e); do
        case $name in
            SMOKEBOX_GAME_URL) ;;
            SMOKEBOX_*|CONTAINER_ID|CONTAINER_API_KEY|NVIDIA_*|PROTONPATH) printf 'export %s=%q\n' "$name" "${!name}" ;;
        esac
    done > "$env_file"
)

if [[ ! -x $tools/onstart.sh || ${SMOKEBOX_TOOLS_REFRESH:-0} == 1 ]]; then
    tmp=$(mktemp -d)
    trap 'rm -rf -- "$tmp"' EXIT
    curl -fsSL --retry 5 --retry-delay 5 -o "$tmp/tools.tar.gz" "$url"
    if [[ -n ${SMOKEBOX_TOOLS_SHA256:-} ]]; then
        echo "$SMOKEBOX_TOOLS_SHA256  $tmp/tools.tar.gz" | sha256sum -c -
    fi
    mkdir -p "$tmp/x"
    # A GitHub archive has one top-level folder; keep only tools/smokebox.
    tar -xzf "$tmp/tools.tar.gz" -C "$tmp/x" --wildcards --strip-components=3 '*/tools/smokebox/*'
    mkdir -p "$tools"
    cp -a "$tmp/x/." "$tools/"
    chmod +x "$tools"/*.sh "$tools"/*.py
fi

exec bash "$tools/onstart.sh"
