#!/usr/bin/env bash
# Smokebox boot script. bootstrap.sh runs it on every start of the Vast
# instance; it is safe to run again by hand. In order:
#
#   1. reset the idle clock and start the idle watchdog (first, so a box that
#      fails a later step still stops itself instead of billing all night);
#   2. join Tailscale in userspace mode (no TUN device in a Vast container);
#   3. check that Vulkan sees a real GPU, and fail loudly if not;
#   4. fetch the game image, only when it is not already on disk.
#
# See README.md in this folder for every variable.
set -euo pipefail

here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
env_file=${SMOKEBOX_ENV_FILE:-/etc/smokebox.env}
# shellcheck source=/dev/null
if [[ -r $env_file ]]; then source "$env_file"; fi

root=${SMOKEBOX_ROOT:-/workspace/smokebox}
game_dir=${SMOKEBOX_GAME_DIR:-$root/game}
state=${SMOKEBOX_STATE_DIR:-/run/smokebox}
last_job=${SMOKEBOX_LAST_JOB:-/run/last_job}
watchdog=${SMOKEBOX_WATCHDOG_SCRIPT:-$here/watchdog.sh}

mkdir -p -- "$root" "$state"
exec > >(tee -a -- "$root/onstart.log") 2>&1

say() { printf '[onstart %s] %s\n' "$(date -u +%FT%TZ)" "$*"; }
fail() {
    say "FATAL: $*"
    printf '%s\n' "$*" > "$state/failed"
    exit 1
}
rm -f -- "$state/failed" "$state/ready"

ensure_packages() {
    [[ ${SMOKEBOX_APT:-1} == 1 ]] && command -v apt-get >/dev/null || return 0
    local tool missing=()
    for tool in vulkaninfo:vulkan-tools numactl:numactl taskset:util-linux zstd:zstd \
        cabextract:cabextract curl:curl python3:python3 pgrep:procps; do
        command -v "${tool%%:*}" >/dev/null || missing+=("${tool#*:}")
    done
    ((${#missing[@]})) || return 0
    say "installing ${missing[*]}"
    if ! { DEBIAN_FRONTEND=noninteractive apt-get update -qq &&
        DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends "${missing[@]}"; }; then
        say "WARNING: apt-get could not install ${missing[*]}"
    fi
}

ensure_vastai() {
    command -v vastai >/dev/null && return 0
    say 'installing the vastai CLI for the watchdog'
    python3 -m pip install -q vastai 2>/dev/null ||
        python3 -m pip install -q --break-system-packages vastai ||
        say 'WARNING: no vastai CLI: the watchdog cannot stop this box'
}

# A pid file on a container disk survives stop/start, and its pid can be
# reused, so check that the process really is the watchdog.
start_watchdog() {
    local pidfile=$state/watchdog.pid pid
    if [[ -r $pidfile ]]; then
        pid=$(<"$pidfile")
        if [[ $pid =~ ^[0-9]+$ && -r /proc/$pid/cmdline ]] &&
            tr '\0' ' ' < "/proc/$pid/cmdline" | grep -qF -- "${watchdog##*/}"; then
            say "watchdog already running (pid $pid)"
            return
        fi
    fi
    [[ -n ${CONTAINER_ID:-} && -n ${CONTAINER_API_KEY:-} ]] ||
        say 'WARNING: CONTAINER_ID or CONTAINER_API_KEY unset: the watchdog cannot stop this box'
    env -u TS_AUTHKEY -u SMOKEBOX_GAME_URL setsid nohup bash "$watchdog" \
        >> "$root/watchdog.log" 2>&1 < /dev/null &
    echo $! > "$pidfile"
    say "watchdog started (pid $!)"
}

join_tailscale() {
    if [[ -z ${TS_AUTHKEY:-} ]]; then
        say 'TS_AUTHKEY unset: not joining Tailscale'
        return
    fi
    local sock=$state/tailscaled.sock i
    if ! command -v tailscaled >/dev/null && [[ ${SMOKEBOX_INSTALL_TAILSCALE:-1} == 1 ]]; then
        say 'installing Tailscale'
        # The installer may fail to enable a service in a container; the
        # binaries are what matter.
        curl -fsSL https://tailscale.com/install.sh | sh || true
    fi
    command -v tailscaled >/dev/null || fail 'tailscaled is not installed'
    if tailscale --socket="$sock" status >/dev/null 2>&1; then
        say 'Tailscale already up'
        return
    fi
    # Userspace networking: Vast containers have no /dev/net/tun. State in
    # memory plus an ephemeral key: the node leaves the tailnet when it stops.
    setsid nohup tailscaled --tun=userspace-networking --state=mem: --socket="$sock" \
        >> "$root/tailscaled.log" 2>&1 < /dev/null &
    for ((i = 0; i < 30; i++)); do
        [[ -S $sock ]] && break
        sleep 1
    done
    tailscale --socket="$sock" up --auth-key="$TS_AUTHKEY" \
        --hostname="${SMOKEBOX_TS_HOSTNAME:-vodka-smokebox}" --ssh="${SMOKEBOX_TS_SSH:-true}" \
        --accept-dns=false || fail 'tailscale up failed (expired or single-use key?)'
    say "Tailscale up as ${SMOKEBOX_TS_HOSTNAME:-vodka-smokebox}"
}

check_vulkan() {
    local summary gpus
    command -v vulkaninfo >/dev/null || fail 'vulkaninfo not found (install vulkan-tools)'
    summary=$(vulkaninfo --summary 2>&1) ||
        fail "vulkaninfo failed. Is NVIDIA_DRIVER_CAPABILITIES missing 'graphics'?"$'\n'"$summary"
    printf '%s\n' "$summary" > "$state/vulkaninfo.txt"
    # llvmpipe is PHYSICAL_DEVICE_TYPE_CPU and does not count.
    gpus=$(grep -cE 'deviceType += PHYSICAL_DEVICE_TYPE_(DISCRETE|INTEGRATED)_GPU' <<< "$summary" || true)
    ((gpus > 0)) ||
        fail "no Vulkan graphics device, only: $(grep -E 'deviceName' <<< "$summary" | tr -s ' ' | paste -sd, -)"
    if [[ -n ${SMOKEBOX_EXPECT_GPUS:-} ]] && ((gpus < SMOKEBOX_EXPECT_GPUS)); then
        fail "Vulkan sees $gpus GPUs, expected $SMOKEBOX_EXPECT_GPUS"
    fi
    say "Vulkan sees $gpus GPU(s)"
}

# The image is a tar archive (any compression GNU tar detects) of the game
# folder. Only a fresh box downloads it; the marker is written last, so an
# interrupted download or extraction is retried on the next boot.
fetch_game() {
    if [[ -f $game_dir/.smokebox-complete ]]; then
        say "game image present at $game_dir"
        return
    fi
    [[ -n ${SMOKEBOX_GAME_URL:-} ]] ||
        fail "no game image at $game_dir and SMOKEBOX_GAME_URL is unset"
    local part=$root/game-image.part staging=$game_dir.partial
    # Never log the URL: a presigned URL is a credential.
    say 'downloading the game image'
    local get=(curl -fSL --no-progress-meter --retry 5 --retry-delay 10 -o "$part")
    # Resume a partial download; start over if the server refuses ranges.
    "${get[@]}" -C - "$SMOKEBOX_GAME_URL" ||
        { rm -f -- "$part"; "${get[@]}" "$SMOKEBOX_GAME_URL"; } ||
        fail 'game image download failed'
    if [[ -n ${SMOKEBOX_GAME_SHA256:-} ]]; then
        echo "$SMOKEBOX_GAME_SHA256  $part" | sha256sum -c --quiet - ||
            { rm -f -- "$part"; fail 'game image checksum mismatch'; }
    fi
    rm -rf -- "$staging"
    mkdir -p -- "$staging"
    tar -xf "$part" -C "$staging" || fail 'could not extract the game image'
    rm -rf -- "$game_dir"
    mv -- "$staging" "$game_dir"
    touch -- "$game_dir/.smokebox-complete"
    rm -f -- "$part"
    say "game image ready at $game_dir"
}

say "boot on ${CONTAINER_ID:-unknown instance}"
touch -- "$last_job"
ensure_packages
ensure_vastai
start_watchdog
join_tailscale
unset TS_AUTHKEY
check_vulkan
fetch_game
touch -- "$state/ready"
say 'ready'
