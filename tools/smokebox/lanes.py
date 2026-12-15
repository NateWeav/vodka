#!/usr/bin/env python3
"""Run VODKA smoke lanes in parallel on the smokebox.

Each lane is one `linux/run.sh` game launch from a VODKA build folder (an
extracted Linux package or a checkout with a built vodka.exe), on its own GPU
(`VKD3D_VULKAN_DEVICE`), its own Proton prefix, saves and cache, inside a
headless gamescope, pinned to whole L3 groups of the socket its GPU hangs
off. A lane passes when the game is still running at the end of
`--duration` with no crash, no hang and no lost device in its logs.

    lanes.py --plan                       # show GPUs, sockets and pinning
    lanes.py --build /workspace/smokebox/builds/abc123
    lanes.py --build A --build B --lanes 4 --duration 900
    lanes.py --build A --rounds 5         # same build everywhere, 5 times

Results go to $SMOKEBOX_ROOT/results/<UTC time>/round<r>/lane<n>/. The idle
marker (/run/last_job) is touched before and after every run.

Only the Python standard library is used.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

ROOT = Path(os.environ.get("SMOKEBOX_ROOT", "/workspace/smokebox"))
LAST_JOB = Path(os.environ.get("SMOKEBOX_LAST_JOB", "/run/last_job"))

# Lines that fail a lane wherever they appear in its logs.
DEVICE_LOST = re.compile(
    r"DXGI_ERROR_DEVICE_(REMOVED|HUNG|RESET)|VK_ERROR_DEVICE_LOST|device (was )?(removed|lost)|lost device",
    re.I,
)
CRASH = re.compile(
    r"panicked at|Unhandled exception|Unhandled page fault|EXCEPTION_ACCESS_VIOLATION|wine: .*crash",
    re.I,
)
GPU_TYPES = ("DISCRETE_GPU", "INTEGRATED_GPU", "VIRTUAL_GPU")


# --- CPU lists -------------------------------------------------------------


def parse_cpulist(text: str) -> set[int]:
    cpus: set[int] = set()
    for part in text.strip().split(","):
        part = part.strip()
        if not part:
            continue
        lo, _, hi = part.partition("-")
        cpus.update(range(int(lo), int(hi or lo) + 1))
    return cpus


def format_cpulist(cpus) -> str:
    out, run = [], []
    for cpu in sorted(cpus):
        if run and cpu == run[-1] + 1:
            run.append(cpu)
            continue
        if run:
            out.append(f"{run[0]}-{run[-1]}" if len(run) > 1 else str(run[0]))
        run = [cpu]
    if run:
        out.append(f"{run[0]}-{run[-1]}" if len(run) > 1 else str(run[0]))
    return ",".join(out)


def read(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except OSError:
        return None


# --- GPUs ------------------------------------------------------------------


@dataclass
class Gpu:
    index: int  # Vulkan enumeration index: the value of VKD3D_VULKAN_DEVICE
    name: str
    pci: str | None = None  # dddd:bb:dd.f
    numa: int | None = None
    local_cpus: set[int] = field(default_factory=set)


def parse_vulkaninfo(text: str) -> list[Gpu]:
    """GPUs from `vulkaninfo` output, in enumeration order, without CPU devices.

    The full output carries VkPhysicalDevicePCIBusInfoPropertiesEXT, which
    ties a Vulkan index to a PCI device; `--summary` gives names only.
    """
    found: dict[int, dict] = {}
    current = None
    for raw in text.splitlines():
        line = raw.strip()
        m = re.match(r"^GPU(\d+):?$", line)
        if m:
            current = found.setdefault(int(m.group(1)), {})
            continue
        if current is None:
            continue
        m = re.match(r"^(deviceName|deviceType|pciDomain|pciBus|pciDevice|pciFunction)\s*=\s*(.+)$", line)
        if m and m.group(1) not in current:
            current[m.group(1)] = m.group(2).strip()
    gpus = []
    for index in sorted(found):
        info = found[index]
        if not any(t in info.get("deviceType", "") for t in GPU_TYPES):
            continue
        pci = None
        if all(k in info for k in ("pciDomain", "pciBus", "pciDevice", "pciFunction")):
            # Older vulkaninfo prints these in decimal, newer in hex.
            pci = "{:04x}:{:02x}:{:02x}.{:x}".format(
                *(int(info[k], 16 if info[k].lower().startswith("0x") else 10)
                  for k in ("pciDomain", "pciBus", "pciDevice", "pciFunction"))
            )
        gpus.append(Gpu(index=index, name=info.get("deviceName", "?"), pci=pci))
    return gpus


def normalize_pci(bus_id: str) -> str:
    """`00000000:81:00.0` (nvidia-smi) to `0000:81:00.0` (sysfs)."""
    domain, _, rest = bus_id.strip().lower().rpartition(":")
    domain, _, bus = domain.rpartition(":") if domain.count(":") else ("", "", domain)
    return f"{int(domain or '0', 16):04x}:{bus}:{rest}"


def parse_nvidia_topo(topo: str, bus_ids: str) -> dict[str, tuple[set[int], int | None]]:
    """PCI address to (CPU affinity, NUMA node) from `nvidia-smi topo -m`.

    `bus_ids` is `nvidia-smi --query-gpu=index,pci.bus_id --format=csv,noheader`.
    The matrix cells (X, SYS, NODE, PHB, PIX, NV#) never look like a CPU
    list, so the first cell that does is the CPU affinity, the next the node.
    """
    pci_of = {}
    for line in bus_ids.splitlines():
        if "," in line:
            index, bus = (s.strip() for s in line.split(",", 1))
            pci_of[f"GPU{index}"] = normalize_pci(bus)
    out = {}
    for line in topo.splitlines():
        cells = [c.strip() for c in line.split("\t")]
        if not cells or cells[0] not in pci_of:
            continue
        rest = cells[1:]
        for i, cell in enumerate(rest):
            if re.fullmatch(r"\d+(-\d+)?(,\d+(-\d+)?)*", cell):
                node = rest[i + 1] if i + 1 < len(rest) and rest[i + 1].isdigit() else None
                out[pci_of[cells[0]]] = (parse_cpulist(cell), int(node) if node else None)
                break
    return out


def locate_gpus(gpus: list[Gpu], sysfs: Path, topo: dict | None) -> None:
    """Fill each GPU's NUMA node and local CPUs: sysfs first, nvidia-smi after."""
    for gpu in gpus:
        if gpu.pci:
            dev = sysfs / "bus/pci/devices" / gpu.pci
            node = read(dev / "numa_node")
            if node and node.lstrip("-").isdigit() and int(node) >= 0:
                gpu.numa = int(node)
            cpus = read(dev / "local_cpulist")
            if cpus:
                gpu.local_cpus = parse_cpulist(cpus)
        if gpu.pci and topo and gpu.pci in topo:
            cpus, node = topo[gpu.pci]
            if not gpu.local_cpus:
                gpu.local_cpus = cpus
            if gpu.numa is None:
                gpu.numa = node


# --- CPU topology and lane placement ---------------------------------------


@dataclass
class Cpu:
    package: int
    l3: frozenset[int]


def read_cpus(sysfs: Path, allowed: set[int]) -> dict[int, Cpu]:
    cpus = {}
    for cpu in sorted(allowed):
        base = sysfs / f"devices/system/cpu/cpu{cpu}"
        package = read(base / "topology/physical_package_id")
        l3 = frozenset({cpu})
        for cache in sorted((base / "cache").glob("index*")):
            if read(cache / "level") == "3":
                shared = read(cache / "shared_cpu_list")
                if shared:
                    l3 = frozenset(parse_cpulist(shared))
                break
        cpus[cpu] = Cpu(int(package) if package and package.isdigit() else 0, l3)
    return cpus


@dataclass
class Lane:
    lane: int
    gpu: Gpu
    cpus: set[int]
    socket: list[int]
    l3_groups: int


def plan_lanes(gpus: list[Gpu], lanes: int, cpus: dict[int, Cpu]) -> list[Lane]:
    """Lane i takes GPU i (wrapping if there are fewer GPUs), and the lanes
    on one socket split that socket's L3 groups evenly, whole groups only.
    Groups left over stay free for gamescope, wineserver and the system.
    """
    if not gpus:
        raise SystemExit("no Vulkan GPUs to run lanes on")
    allowed = set(cpus)
    by_socket: dict[tuple[int, ...], list[int]] = {}
    chosen = [gpus[i % len(gpus)] for i in range(lanes)]
    for i, gpu in enumerate(chosen):
        packages = {cpus[c].package for c in gpu.local_cpus if c in cpus}
        socket = tuple(sorted(packages)) if packages else tuple(sorted({c.package for c in cpus.values()}))
        by_socket.setdefault(socket, []).append(i)
    plans: dict[int, Lane] = {}
    for socket, members in by_socket.items():
        socket_cpus = {c for c in allowed if cpus[c].package in socket}
        groups = sorted({frozenset(cpus[c].l3 & socket_cpus) for c in socket_cpus} - {frozenset()}, key=min)
        # Prefer groups this container may use whole (a rented share of a
        # machine can be given part of a group).
        whole = [g for g in groups if len(g) == len(cpus[min(g)].l3)]
        groups = whole if len(whole) >= len(members) else groups
        per = len(groups) // len(members)
        for j, i in enumerate(members):
            mine = groups[j * per:(j + 1) * per] if per else [groups[j % len(groups)]]
            plans[i] = Lane(
                lane=i,
                gpu=chosen[i],
                cpus=set().union(*mine),
                socket=list(socket),
                l3_groups=len(mine),
            )
    return [plans[i] for i in range(lanes)]


def pin_command(lane: Lane, tool: str) -> list[str]:
    cpus = format_cpulist(lane.cpus)
    if tool == "numactl":
        cmd = ["numactl", f"--physcpubind={cpus}"]
        if lane.gpu.numa is not None:
            cmd.append(f"--membind={lane.gpu.numa}")
        return cmd
    if tool == "numactl-cpu":
        return ["numactl", f"--physcpubind={cpus}"]
    if tool == "taskset":
        return ["taskset", "-c", cpus]
    return []


def pick_pin_tool(lane: Lane) -> str:
    """numactl with --membind needs set_mempolicy, which some container
    profiles refuse; fall back to CPU binding only, then to taskset."""
    for tool in ("numactl", "numactl-cpu", "taskset"):
        cmd = pin_command(lane, tool)
        if shutil.which(cmd[0]) and subprocess.run(cmd + ["true"], capture_output=True).returncode == 0:
            return tool
    print("lanes: WARNING: neither numactl nor taskset works; lanes are not pinned", file=sys.stderr)
    return "none"


def discover(args) -> tuple[list[Gpu], dict[int, Cpu]]:
    sysfs = Path(args.sysfs)
    if args.vulkaninfo:
        text = Path(args.vulkaninfo).read_text()
    else:
        text = subprocess.run(["vulkaninfo"], capture_output=True, text=True, timeout=120).stdout
    gpus = parse_vulkaninfo(text)
    topo = None
    if args.nvidia_topo:
        topo_text, ids = (Path(p).read_text() for p in args.nvidia_topo.split(","))
        topo = parse_nvidia_topo(topo_text, ids)
    elif shutil.which("nvidia-smi"):
        try:
            topo = parse_nvidia_topo(
                subprocess.run(["nvidia-smi", "topo", "-m"], capture_output=True, text=True, timeout=60).stdout,
                subprocess.run(
                    ["nvidia-smi", "--query-gpu=index,pci.bus_id", "--format=csv,noheader"],
                    capture_output=True, text=True, timeout=60,
                ).stdout,
            )
        except (OSError, subprocess.SubprocessError):
            topo = None
    locate_gpus(gpus, sysfs, topo)
    allowed = parse_cpulist(args.cpus) if args.cpus else os.sched_getaffinity(0)
    return gpus, read_cpus(sysfs, allowed)


# --- Running lanes ----------------------------------------------------------


def wine_path(path: Path) -> str:
    return "Z:" + str(path).replace("/", "\\")


def touch(path: Path) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    except OSError as e:
        print(f"lanes: cannot touch {path}: {e}", file=sys.stderr)


def lane_processes(token: str) -> list[int]:
    """Every process carrying the lane's token, including Wine and Proton
    processes that left the lane's session."""
    pids = []
    needle = f"SMOKEBOX_LANE_TOKEN={token}".encode()
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                if needle in (entry / "environ").read_bytes():
                    pids.append(int(entry.name))
            except OSError:
                pass
    return pids


def cpu_ticks(pids: list[int]) -> int:
    total = 0
    for pid in pids:
        try:
            fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
            total += int(fields[11]) + int(fields[12])  # utime, stime
        except (OSError, IndexError, ValueError):
            pass
    return total


def kill_lane(proc: subprocess.Popen, token: str, grace: float = 10.0) -> None:
    """Stop the launcher and everything carrying the lane's token. Run it
    even after the launcher exits: Wine and Proton processes outlive it."""
    if proc.poll() is not None and not lane_processes(token):
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        targets = set(lane_processes(token))
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            pass
        for pid in targets:
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline and (proc.poll() is None or lane_processes(token)):
            time.sleep(0.2)
        if proc.poll() is not None and not lane_processes(token):
            return
    proc.wait(timeout=5)


@dataclass
class Run:
    lane: Lane
    build: Path
    out: Path
    cmd: list[str]
    env: dict[str, str]
    token: str
    proc: subprocess.Popen | None = None
    started: float = 0.0
    status: str = "pending"
    reason: str = ""
    exit_code: int | None = None
    seen: dict[str, int] = field(default_factory=dict)
    last_activity: float = 0.0
    last_ticks: int = -1
    last_size: int = -1


def lane_command(args, lane: Lane, build: Path, pin: str) -> list[str]:
    cmd = ["bash", str(build / "linux/run.sh"), str(args.game), "--", *args.vodka_args]
    if args.display == "gamescope":
        w, h = args.resolution.split("x")
        cmd = ["gamescope", "--backend", "headless", "-W", w, "-H", h, "-w", w, "-h", h, "--", *cmd]
    elif args.display == "xvfb":
        cmd = ["xvfb-run", "-a", "-s", f"-screen 0 {args.resolution}x24", *cmd]
    return pin_command(lane, pin) + cmd


def lane_env(args, lane: Lane, out: Path, token: str) -> dict[str, str]:
    state = args.state / f"lane{lane.lane}"
    env = dict(os.environ)
    env.update(
        SMOKEBOX_LANE_TOKEN=token,
        VKD3D_VULKAN_DEVICE=str(lane.gpu.index),
        LARP_HOST=args.host,
        LARP_LINUX_DATA=str(state / "data"),
        LARP_LINUX_CACHE=str(state / "cache"),
        LARP_LOG_FILE=str(out / "vodka.log"),
        # VODKA saves every power-of-two frame as a half-size PNG here: the
        # lane's screenshots, independent of the compositor.
        LARP_CAPTURE=wine_path(out / "frames"),
        PROTON_LOG="1",
        PROTON_LOG_DIR=str(out),
    )
    if env.get("VODKA_RUNNER", "proton") == "proton":
        env["WINEPREFIX"] = str(state / "prefix")
    # run.sh exposes its own paths to Proton's container; add the results.
    vessel = env.get("PRESSURE_VESSEL_FILESYSTEMS_RW")
    env["PRESSURE_VESSEL_FILESYSTEMS_RW"] = f"{vessel}:{out}" if vessel else str(out)
    return env


def scan_logs(run: Run, final: bool = False) -> None:
    """Read the complete lines the lane's logs gained since the last look.

    A line still being written is left for the next look, so a message split
    across two reads is still matched; `final` reads to the end of the file.
    """
    size = 0
    for path in [run.out / "console.log", run.out / "vodka.log", *run.out.glob("steam-*.log")]:
        try:
            with path.open("rb") as f:
                start = run.seen.get(path.name, 0)
                f.seek(start)
                chunk = f.read()
        except OSError:
            continue
        size += start + len(chunk)
        end = len(chunk) if final else chunk.rfind(b"\n") + 1
        # A runaway line without a newline is read once it reaches 1 MiB.
        if not end and len(chunk) >= 1 << 20:
            end = len(chunk)
        chunk = chunk[:end]
        run.seen[path.name] = start + end
        text = chunk.decode("utf-8", "replace")
        for pattern, status in ((DEVICE_LOST, "device-lost"), (CRASH, "crash")):
            m = pattern.search(text)
            if m and run.status == "running":
                line = text[text.rfind("\n", 0, m.start()) + 1:].split("\n", 1)[0]
                run.status, run.reason = status, f"{path.name}: {line.strip()[:300]}"
    if size != run.last_size:
        run.last_size, run.last_activity = size, time.monotonic()


def collect(run: Run, args, since: float) -> None:
    """Crash dumps from the lane's prefix, saves and cache, and a GPU snapshot."""
    state = args.state / f"lane{run.lane.lane}"
    dumps = run.out / "dumps"
    for path in state.rglob("*"):
        try:
            if path.suffix.lower() in (".dmp", ".mdmp") and path.is_file() and path.stat().st_mtime >= since:
                dumps.mkdir(exist_ok=True)
                shutil.copy2(path, dumps / path.name)
        except OSError:
            pass
    frames = sorted((run.out / "frames").glob("*.png"))
    (run.out / "result.json").write_text(
        json.dumps(
            {
                "lane": run.lane.lane,
                "status": run.status,
                "reason": run.reason,
                "exit_code": run.exit_code,
                "build": str(run.build),
                "vulkan_device": run.lane.gpu.index,
                "gpu": run.lane.gpu.name,
                "pci": run.lane.gpu.pci,
                "numa": run.lane.gpu.numa,
                "cpus": format_cpulist(run.lane.cpus),
                "screenshots": [f.name for f in frames],
                "command": run.cmd,
            },
            indent=1,
        )
    )


def warm_prefixes(args, runs: list[Run]) -> None:
    """The first Proton start of a prefix creates it, and umu may fetch its
    runtime: do that once per lane, one after another, before the timed run."""
    for run in runs:
        prefix = Path(run.env.get("WINEPREFIX", ""))
        if not run.env.get("WINEPREFIX") or (prefix / "drive_c").is_dir() or (prefix / "pfx/drive_c").is_dir():
            continue
        print(f"lanes: lane {run.lane.lane}: creating Proton prefix {prefix}", file=sys.stderr)
        with (run.out / "prefix-setup.log").open("wb") as log:
            try:
                subprocess.run(
                    ["bash", str(run.build / "linux/run.sh"), "--config"],
                    env=run.env, stdout=log, stderr=subprocess.STDOUT, timeout=args.prefix_timeout,
                    start_new_session=True,
                )
            except subprocess.TimeoutExpired:
                print(f"lanes: lane {run.lane.lane}: prefix setup timed out; see prefix-setup.log", file=sys.stderr)


def run_round(args, plans: list[Lane], pin: str, out_root: Path) -> list[Run]:
    runs = []
    for lane in plans:
        build = args.build[lane.lane % len(args.build)]
        out = out_root / f"lane{lane.lane}"
        if not args.dry_run:
            (out / "frames").mkdir(parents=True)
        token = uuid.uuid4().hex
        runs.append(Run(lane, build, out, lane_command(args, lane, build, pin), lane_env(args, lane, out, token), token))
    if args.dry_run:
        for run in runs:
            keys = ("VKD3D_VULKAN_DEVICE", "LARP_HOST", "WINEPREFIX", "LARP_LINUX_DATA", "LARP_LINUX_CACHE",
                    "LARP_LOG_FILE", "LARP_CAPTURE")
            print(json.dumps({"lane": run.lane.lane, "env": {k: run.env.get(k) for k in keys}, "cmd": run.cmd}))
        return runs
    warm_prefixes(args, runs)
    start = time.time()
    schedule = {run.lane.lane: time.monotonic() + i * args.stagger for i, run in enumerate(runs)}
    try:
        while True:
            now = time.monotonic()
            for run in runs:
                if run.status == "pending" and now >= schedule[run.lane.lane]:
                    console = (run.out / "console.log").open("wb")
                    run.proc = subprocess.Popen(
                        run.cmd, env=run.env, stdout=console, stderr=subprocess.STDOUT,
                        stdin=subprocess.DEVNULL, start_new_session=True,
                    )
                    console.close()
                    run.started = run.last_activity = now
                    run.status = "running"
                    print(f"lanes: lane {run.lane.lane} started on Vulkan device {run.lane.gpu.index}, "
                          f"CPUs {format_cpulist(run.lane.cpus)}", file=sys.stderr)
                if run.status != "running":
                    continue
                scan_logs(run)
                ticks = cpu_ticks(lane_processes(run.token))
                if ticks != run.last_ticks:
                    run.last_ticks, run.last_activity = ticks, now
                code = run.proc.poll()
                if run.status != "running":
                    pass
                elif code is not None:
                    run.exit_code = code
                    run.status = "crash" if code else "exited"
                    run.reason = f"exited after {now - run.started:.0f} s with code {code}"
                elif now - run.last_activity >= args.hang_timeout:
                    run.status, run.reason = "hang", f"no log output or CPU time for {args.hang_timeout:.0f} s"
                elif now - run.started >= args.duration:
                    run.status, run.reason = "pass", f"running after {args.duration:.0f} s"
                if run.status != "running":
                    kill_lane(run.proc, run.token)
                    run.exit_code = run.proc.returncode if run.exit_code is None else run.exit_code
                    scan_logs(run, final=True)
                    print(f"lanes: lane {run.lane.lane}: {run.status} ({run.reason})", file=sys.stderr)
            if all(run.status not in ("pending", "running") for run in runs):
                break
            time.sleep(args.poll)
    finally:
        for run in runs:
            if run.proc:
                kill_lane(run.proc, run.token)
                if run.status == "running":
                    run.status, run.reason = "aborted", "runner interrupted"
            collect(run, args, start)
    return runs


def gpu_snapshot(path: Path) -> None:
    if shutil.which("nvidia-smi"):
        with path.open("w") as f:
            subprocess.run(
                ["nvidia-smi", "--query-gpu=index,pci.bus_id,name,driver_version,memory.used,memory.total",
                 "--format=csv"], stdout=f, stderr=subprocess.STDOUT, timeout=60,
            )


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--build", action="append", type=Path, default=[],
                   help="VODKA build folder (repeat to spread builds over lanes; one build runs on every lane)")
    p.add_argument("--game", type=Path, default=Path(os.environ.get("SMOKEBOX_GAME_DIR", ROOT / "game")))
    p.add_argument("--lanes", type=int, default=int(os.environ.get("SMOKEBOX_LANES", 4)))
    p.add_argument("--rounds", type=int, default=1, help="repeat the whole run, to shake out flaky crashes")
    p.add_argument("--duration", type=float, default=600, help="seconds a lane must keep running to pass")
    p.add_argument("--hang-timeout", type=float, default=300,
                   help="fail a lane whose logs and CPU time stand still this long")
    p.add_argument("--stagger", type=float, default=float(os.environ.get("SMOKEBOX_STAGGER", 45)),
                   help="seconds between lane starts (the lanes share one disk)")
    p.add_argument("--host", choices=("d3d12", "vulkan"), default=os.environ.get("LARP_HOST", "d3d12"),
                   help="LARP_HOST; vulkan under Proton is untested upstream and ignores VKD3D_VULKAN_DEVICE")
    p.add_argument("--display", choices=("gamescope", "xvfb", "none"), default="gamescope")
    p.add_argument("--resolution", default="1920x1080")
    p.add_argument("--no-pin", action="store_true", help="do not pin lanes to CPUs")
    p.add_argument("--state", type=Path, default=ROOT / "lanes",
                   help="per-lane prefixes, saves and caches (kept between runs)")
    p.add_argument("--results", type=Path, default=ROOT / "results")
    p.add_argument("--prefix-timeout", type=float, default=1200)
    p.add_argument("--poll", type=float, default=2.0)
    p.add_argument("--plan", action="store_true", help="print the lane plan as JSON and exit")
    p.add_argument("--dry-run", action="store_true", help="print each lane's command and exit")
    # Inputs for tests and for checking a plan away from the box.
    p.add_argument("--sysfs", default="/sys", help=argparse.SUPPRESS)
    p.add_argument("--vulkaninfo", help=argparse.SUPPRESS)
    p.add_argument("--nvidia-topo", help=argparse.SUPPRESS)
    p.add_argument("--cpus", help=argparse.SUPPRESS)
    p.add_argument("vodka_args", nargs="*", help="options for `vodka run` (after --); default: --console series-s")
    args = p.parse_args(argv)
    args.vodka_args = args.vodka_args or ["--console", "series-s"]

    gpus, cpus = discover(args)
    plans = plan_lanes(gpus, args.lanes, cpus)
    if args.host == "vulkan":
        print("lanes: WARNING: LARP_HOST=vulkan does not read VKD3D_VULKAN_DEVICE; "
              "lanes may share a GPU", file=sys.stderr)
    if args.plan:
        print(json.dumps([
            {**asdict(lane), "gpu": {**asdict(lane.gpu), "local_cpus": format_cpulist(lane.gpu.local_cpus)},
             "cpus": format_cpulist(lane.cpus)} for lane in plans
        ], indent=1))
        return 0
    if not args.build:
        p.error("--build is required")
    args.build = [b.resolve() for b in args.build]
    for build in args.build:
        if not (build / "linux/run.sh").is_file():
            p.error(f"{build} has no linux/run.sh; pass an extracted VODKA Linux package or a checkout")
    if args.no_pin:
        pin = "none"
    elif args.dry_run:
        pin = "numactl"
    else:
        pin = pick_pin_tool(plans[0])
    if args.dry_run:
        run_round(args, plans, pin, args.results / "dry-run")
        return 0

    args.state.mkdir(parents=True, exist_ok=True)
    lock = (args.state / "lanes.lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("lanes: another lane run is in progress", file=sys.stderr)
        return 2
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    touch(LAST_JOB)
    failed = 0
    try:
        for r in range(args.rounds):
            out = args.results / stamp / f"round{r}"
            runs = run_round(args, plans, pin, out)
            gpu_snapshot(out / "nvidia-smi.csv")
            summary = [json.loads((run.out / "result.json").read_text()) for run in runs]
            (out / "summary.json").write_text(json.dumps(summary, indent=1))
            for s in summary:
                print(f"round {r} lane {s['lane']}: {s['status']:<11} device {s['vulkan_device']} "
                      f"cpus {s['cpus']}  {s['reason']}")
            failed += sum(s["status"] != "pass" for s in summary)
    finally:
        touch(LAST_JOB)
    print(f"results: {args.results / stamp}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
