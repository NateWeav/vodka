# Smokebox: Tier 3 smoke tests on Vast.ai

The smokebox is one rented Linux instance on Vast.ai with four GPUs. The target is four RTX 3060 12 GB cards on a two-socket EPYC 7B12 host. It runs a VODKA build under Proton in four parallel lanes. Each lane uses its own GPU, Proton prefix and CPU cores. A run answers whether the build starts and keeps running without crashing, hanging or losing its device. It is advisory, not a merge gate. Read the limits in [docs/testing.md](../../docs/testing.md#tier-3-the-smokebox-vastai-linux-proton) first.

| File | Runs on | Purpose |
| --- | --- | --- |
| `box.py` | Your machine | `up`, `down` and `status` for the instance. It wraps the `vastai` CLI. |
| `bootstrap.sh` | Box, as the Vast onstart script | Fetches these tools once, then runs `onstart.sh`. |
| `onstart.sh` | Box, every boot | Resets the idle clock and starts the watchdog. It joins Tailscale, checks Vulkan and fetches the game image on a fresh box. |
| `watchdog.sh` | Box | Stops the instance after 20 idle minutes. It never destroys it. |
| `lanes.py` | Box | Runs the lanes and collects logs, crash dumps and screenshots. |
| `box.env.example` | Your machine | Template for the controller environment. |
| `systemd/` | Your machine | Nightly hard-stop timer. |

Everything uses Bash and the Python 3.10+ standard library. Nothing here has been run against a real Vast instance yet. The controller is tested against a fake `vastai` CLI. The box scripts are tested with fake `vulkaninfo`, `vastai` and builds (`tests/`).

## Box image

`box.py` creates the instance with `NVIDIA_DRIVER_CAPABILITIES=all`. Without the `graphics` capability, the container has no NVIDIA Vulkan driver, and `onstart.sh` fails the Vulkan check. The image needs:

- Installed by `onstart.sh` if missing (on apt-based images): `vulkan-tools`, `numactl`, `util-linux` (`taskset`), `procps`, `curl`, `zstd`, `cabextract`, `python3`, plus Tailscale (official install script) and the `vastai` CLI (pip).
- Must be in the image: `gamescope` 3.14 or newer, for `--backend headless`. Ubuntu 24.04 packages it. The image also needs [umu-launcher](https://github.com/Open-Wine-Components/umu-launcher) (`umu-run`) and GE-Proton or Proton Experimental in a Steam location, or `PROTONPATH`. Use `xvfb` if you run lanes with `--display xvfb`.

Tools installed by hand survive stop and start, because the container disk is kept. A replacement box rented by `box up` starts from the image again, so a custom image with these tools is the reliable option.

## Setup

1. **Vast API key, controller only.** Run `pip install vastai`, then `vastai set api-key <key>` on the machine that runs `box.py`. The box never sees this key. Its watchdog uses Vast's per-instance `CONTAINER_API_KEY`.
2. **Tailscale key.** Create an auth key that is **reusable, ephemeral, pre-approved** and tagged (for example `tag:smokebox`). Restrict the tag with an ACL. The box keeps Tailscale state in memory and joins again after every restart with the same key, so a single-use key works only once. Ephemeral nodes leave the tailnet when the box stops.
3. **Game image.** Pack the game folder, the one that contains `game_scarlett_master.exe` or a `game/` subfolder, as a tar archive. Any compression GNU tar detects works, such as `tar -I zstd -cf game.tar.zst -C /path/to/title .`. Upload it to a storage bucket and set `SMOKEBOX_GAME_URL` to a presigned URL. Only a fresh box downloads it. Restarts find it on disk (`$SMOKEBOX_ROOT/game/.smokebox-complete`). The URL never appears in logs and is not saved on the box. `box.py` passes it as instance environment, which the host can read. Use short-lived URLs and regenerate one before `box up`.
4. **Controller environment.** Copy `box.env.example` to a private file, fill it in and load it (`set -a; . ./box.env; set +a`).
5. **First box.** `box.py up` without a saved instance rents one from `SMOKEBOX_OFFER_QUERY`. The new id is saved to `~/.local/state/smokebox/instance.json`. To adopt an existing instance, set `SMOKEBOX_INSTANCE_ID`. Its onstart script must be `bootstrap.sh`, with the same box variables.

## Controller (`box.py`)

```bash
python3 tools/smokebox/box.py up          # start; wait until running
python3 tools/smokebox/box.py status --json
python3 tools/smokebox/box.py down --wait
python3 tools/smokebox/box.py down --all  # every instance labelled vodka-smokebox
```

`up` runs `vastai start instance`, then polls `vastai show instance --raw` every `SMOKEBOX_POLL_SECONDS`. If the instance is still in SCHEDULING after `SMOKEBOX_SCHEDULING_TIMEOUT`, `up` stops it. That happens when the machine's GPUs are rented to someone else. `up` then searches offers (`SMOKEBOX_OFFER_QUERY`, cheapest first by `SMOKEBOX_OFFER_ORDER`) and creates a replacement with the same image, disk, label, onstart script and box variables. The old id is listed under `stopped_not_destroyed` in the state file. It still bills for storage until you run `vastai destroy instance <id>`. Pass `--no-fallback` to fail instead of renting.

Vast's status fields are not documented precisely. `classify()` in `box.py` treats a status message that mentions scheduling as SCHEDULING. It does the same when the instance should run but has not started loading. Check this against a real instance the first time it happens.

Output is meant to be wrapped by a bot. Progress goes to stderr and the result goes to stdout, either as `key=value` pairs or as one JSON object with `--json`. Exit status 0 means success, 1 means failure (including timeouts) and 2 means bad configuration.

| Controller variable | Default | Meaning |
| --- | --- | --- |
| `SMOKEBOX_INSTANCE_ID` | saved state | Instance to control. Overrides the state file. |
| `SMOKEBOX_STATE` | `~/.local/state/smokebox/instance.json` | Saved instance id and replaced ids. |
| `SMOKEBOX_IMAGE` | (none) | Docker image for a replacement box. Required for fallback. |
| `SMOKEBOX_DISK_GB` | `200` | Disk for a replacement box. Size it for the game image, prefixes and caches. |
| `SMOKEBOX_OFFER_QUERY` | `num_gpus=4 gpu_name=RTX_3060 verified=true reliability>0.99 rentable=true` | `vastai search offers` query. |
| `SMOKEBOX_OFFER_ORDER` | `dph_total` | Sort order. The first offer is rented. |
| `SMOKEBOX_CREATE_ARGS` | `--ssh --direct` | Extra `vastai create instance` flags. Do not use `--args`. |
| `SMOKEBOX_LABEL` | `vodka-smokebox` | Label for created boxes, also used by `down --all`. |
| `SMOKEBOX_ONSTART` | `bootstrap.sh` here | Onstart script for created boxes. |
| `SMOKEBOX_POLL_SECONDS` | `10` | Status poll interval. |
| `SMOKEBOX_SCHEDULING_TIMEOUT` | `120` | Seconds in SCHEDULING before fallback. |
| `SMOKEBOX_UP_TIMEOUT` / `SMOKEBOX_DOWN_TIMEOUT` | `900` / `300` | Overall waits. |
| `SMOKEBOX_VASTAI` | `vastai` | CLI command. Tests point it at a fake. |

These variables are copied into a created box's environment when set: `TS_AUTHKEY`, `SMOKEBOX_GAME_URL`, `SMOKEBOX_GAME_SHA256`, `SMOKEBOX_TOOLS_URL`, `SMOKEBOX_TOOLS_REF`, `SMOKEBOX_TOOLS_SHA256`, `SMOKEBOX_TS_HOSTNAME`, `SMOKEBOX_EXPECT_GPUS` and `SMOKEBOX_IDLE_MINUTES`. Vast's `--env` cannot carry spaces or quotes, so `box.py` refuses values that contain them.

### Nightly hard stop

The watchdog stops an idle box from inside. As a backstop, run `box.py down --all --wait` every night from the controller. It stops every labelled instance, including fallback boxes that are no longer the saved one. It runs as the user whose `vastai` key is configured.

```bash
sudo install -m 600 box.env /etc/smokebox/box.env      # KEY=value lines
sudo cp tools/smokebox/systemd/smokebox-hardstop.* /etc/systemd/system/
# edit the checkout path in smokebox-hardstop.service, then:
sudo systemctl daemon-reload && sudo systemctl enable --now smokebox-hardstop.timer
```

Or with cron:

```cron
0 4 * * * set -a; . /etc/smokebox/box.env; set +a; /usr/bin/python3 /opt/vodka/tools/smokebox/box.py down --all --wait >> /var/log/smokebox-hardstop.log 2>&1
```

## On the box

`bootstrap.sh` downloads `tools/smokebox/` from `SMOKEBOX_TOOLS_URL` into `/opt/smokebox` once. The default is GitHub's archive of this repository at `SMOKEBOX_TOOLS_REF`, which defaults to `main`. Set the ref to a branch or commit until these tools are on `main`. Set `SMOKEBOX_TOOLS_SHA256` to pin the archive. The bootstrap writes the `SMOKEBOX_*`, `CONTAINER_*`, `NVIDIA_*` and `PROTONPATH` variables to `/etc/smokebox.env` (mode 600) for later shells. It leaves out `SMOKEBOX_GAME_URL` and `TS_AUTHKEY`.

`onstart.sh` logs to `$SMOKEBOX_ROOT/onstart.log`. It writes `/run/smokebox/ready` on success, or the reason to `/run/smokebox/failed`. It starts the watchdog before any check that can fail, so a broken box still stops itself.

| Box variable | Default | Meaning |
| --- | --- | --- |
| `CONTAINER_ID`, `CONTAINER_API_KEY` | set by Vast | Used by the watchdog to stop this instance. |
| `TS_AUTHKEY` | (none) | Tailscale auth key. Without it, Tailscale is skipped. |
| `SMOKEBOX_TS_HOSTNAME` | `vodka-smokebox` | Tailnet name. |
| `SMOKEBOX_TS_SSH` | `true` | Tailscale SSH (`ssh root@vodka-smokebox`). |
| `SMOKEBOX_GAME_URL` | (none) | Game image URL. Needed only on a fresh box. |
| `SMOKEBOX_GAME_SHA256` | (none) | Expected SHA-256 of the image. |
| `SMOKEBOX_EXPECT_GPUS` | (none) | Fail the boot when Vulkan sees fewer GPUs. |
| `SMOKEBOX_ROOT` | `/workspace/smokebox` | Game, builds, lane state and results. |
| `SMOKEBOX_GAME_DIR` | `$SMOKEBOX_ROOT/game` | Where the image is extracted. |
| `SMOKEBOX_IDLE_MINUTES` | `20` | Idle time before the watchdog stops the box. |
| `SMOKEBOX_WATCHDOG_INTERVAL` | `60` | Watchdog check interval, in seconds. |
| `SMOKEBOX_BUSY_PATTERN` | `vodka.exe`, or Python running `lanes.py` | `pgrep -f` extended regex for processes that count as busy. |
| `SMOKEBOX_LAST_JOB` | `/run/last_job` | Idle marker. |
| `SMOKEBOX_APT`, `SMOKEBOX_INSTALL_TAILSCALE` | `1` | Set to `0` to skip installing missing tools. |

## Running lanes

Copy a build to the box over Tailscale. Use an extracted `vodka-linux-x86_64.tar.gz` or `vodka-win64.zip` with `linux/` beside it, or a checkout built with `linux/build.sh`. Install the shader compiler once per build after reviewing its license, as in the [Linux guide](../../linux/README.md):

```bash
rsync -a --delete ./vodka/ root@vodka-smokebox:/workspace/smokebox/builds/$(git rev-parse --short HEAD)/
ssh root@vodka-smokebox 'cd /workspace/smokebox/builds/<id> && bash linux/setup.sh --install-compiler'
ssh root@vodka-smokebox python3 /opt/smokebox/lanes.py --plan
ssh root@vodka-smokebox python3 /opt/smokebox/lanes.py --build /workspace/smokebox/builds/<id> --duration 600
rsync -a root@vodka-smokebox:/workspace/smokebox/results/ ./smokebox-results/
```

- **Same build on every lane** (the default with one `--build`) catches intermittent crashes. Add `--rounds N` to repeat the run. Pass `--build` several times to spread builds over the lanes (lane *i* gets build *i* mod *n*).
- **Launch:** each lane runs `bash <build>/linux/run.sh <game> -- --console series-s` (override after `--`) inside `gamescope --backend headless`. Its environment sets `VKD3D_VULKAN_DEVICE=<lane GPU>`, `LARP_HOST=d3d12` (`--host vulkan` selects the Vulkan host) and a separate `WINEPREFIX`, `LARP_LINUX_DATA` and `LARP_LINUX_CACHE` under `$SMOKEBOX_ROOT/lanes/lane<n>/`. These are kept between runs, so later runs start warm. A missing prefix is created first with `run.sh --config`, one lane at a time.
- **Staggered starts:** `--stagger` (45 s) separates lane starts, because all lanes load the game from one disk.
- **Pinning:** `--plan` shows it. Each lane's GPU is mapped from its Vulkan index to a PCI address (`vulkaninfo`), then to its socket (`/sys/bus/pci/devices/*/local_cpulist`, or `nvidia-smi topo -m` when sysfs lacks it). The lanes on a socket split that socket's L3 groups evenly, whole groups only, within the CPUs the container may use. Spare groups stay free for gamescope and wineserver. Each lane runs under `numactl --physcpubind=... --membind=<node>`. If the container refuses memory binding, `--membind` is dropped. If `numactl` does not work, `taskset` is used.
- **Pass or fail:** a lane passes if it is still running after `--duration`. It fails with `crash` (non-zero exit, a panic, or an unhandled exception in its logs), `exited` (clean exit too early), `hang` (no log output and no CPU time for `--hang-timeout` seconds), or `device-lost` (`DXGI_ERROR_DEVICE_REMOVED/HUNG/RESET`, `VK_ERROR_DEVICE_LOST`). The exit status is non-zero if any lane fails.
- **Results:** `$SMOKEBOX_ROOT/results/<UTC time>/round<r>/` contains `summary.json`, `nvidia-smi.csv`, and per lane `lane<n>/` with `console.log`, `vodka.log`, the Proton log (`steam-*.log`), `frames/` (VODKA's `LARP_CAPTURE` saves every power-of-two frame as a half-size PNG), `dumps/` (any `.dmp`/`.mdmp` written into the lane's prefix, saves or cache) and `result.json`. Wine writes crash backtraces to the console and Proton logs, not to minidumps.
- `/run/last_job` is touched before and after each run. Only one run at a time is allowed.

## Caveats and unverified parts

- Proton and Linux numbers do not transfer to Windows. Compare frame rate and VRAM only on Tier 2.
- `VKD3D_VULKAN_DEVICE` indexes Vulkan devices as Wine enumerates them. `lanes.py` assumes this matches native `vulkaninfo` order. Check each lane's GPU in `vodka.log` on the first run.
- `--host vulkan` uses Wine's Vulkan directly and ignores `VKD3D_VULKAN_DEVICE`, so lanes can share a GPU. VODKA also describes the Vulkan host under Proton as untested.
- All four 3060s report the same Vulkan vendor and device IDs. gamescope's `--prefer-vk-device` cannot tell them apart, so each gamescope composites on the GPU it picks. Headless gamescope on NVIDIA with several GPUs has not been tested here. `--display xvfb` is the fallback, but it is also untested on NVIDIA.
- Hang detection uses log growth and CPU time. A thread spinning in a deadlock still looks alive.
- The host can read everything on the box, including the instance environment. Results from it are advisory.
