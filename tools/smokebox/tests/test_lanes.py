"""lanes.py: topology parsing, lane placement and the lane loop with a fake build."""

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import lanes  # noqa: E402

# Full `vulkaninfo` output, trimmed: four RTX 3060s (PCI numbers in hex, as
# newer vulkaninfo prints them) and llvmpipe, which must be ignored.
GPU_BLOCK = """\
GPU{i}:
VkPhysicalDeviceProperties:
---------------------------
\tapiVersion        = 1.3.277 (4206869)
\tvendorID          = 0x10de
\tdeviceID          = 0x2504
\tdeviceType        = PHYSICAL_DEVICE_TYPE_DISCRETE_GPU
\tdeviceName        = NVIDIA GeForce RTX 3060
VkPhysicalDevicePCIBusInfoPropertiesEXT:
----------------------------------------
\tpciDomain   = 0x00000000
\tpciBus      = {bus}
\tpciDevice   = 0x00000000
\tpciFunction = 0x00000000
"""
VULKANINFO = (
    "Presentable Surfaces:\n=====================\nGPU id : 0 (NVIDIA GeForce RTX 3060) [VK_KHR_xcb_surface]:\n"
    "Device Properties and Extensions:\n=================================\n"
    + "".join(GPU_BLOCK.format(i=i, bus=bus) for i, bus in enumerate(("0x00000001", "0x00000021", "0x00000081", "0x000000a1")))
    + "GPU4:\nVkPhysicalDeviceProperties:\n\tdeviceType        = PHYSICAL_DEVICE_TYPE_CPU\n"
    "\tdeviceName        = llvmpipe (LLVM 17.0.6, 256 bits)\n"
)
SUMMARY = """\
Devices:
========
GPU0:
\tapiVersion         = 1.3.277
\tdeviceType         = PHYSICAL_DEVICE_TYPE_DISCRETE_GPU
\tdeviceName         = NVIDIA GeForce RTX 3060
GPU1:
\tdeviceType         = PHYSICAL_DEVICE_TYPE_CPU
\tdeviceName         = llvmpipe
"""
TOPO = (
    "\tGPU0\tGPU1\tGPU2\tGPU3\tCPU Affinity\tNUMA Affinity\tGPU NUMA ID\n"
    "GPU0\t X \tNODE\tSYS\tSYS\t0-15,32-47\t0\t\tN/A\n"
    "GPU1\tNODE\t X \tSYS\tSYS\t0-15,32-47\t0\t\tN/A\n"
    "GPU2\tSYS\tSYS\t X \tNODE\t16-31,48-63\t1\t\tN/A\n"
    "GPU3\tSYS\tSYS\tNODE\t X \t16-31,48-63\t1\t\tN/A\n"
    "\nLegend:\n\n  X    = Self\n"
)
BUS_IDS = "0, 00000000:01:00.0\n1, 00000000:21:00.0\n2, 00000000:81:00.0\n3, 00000000:A1:00.0\n"


def make_sysfs(root: Path, with_pci=True):
    """Two sockets of 16 cores (4 L3 groups of 4 cores each) with SMT:
    socket 0 is CPUs 0-15 and their siblings 32-47, socket 1 is 16-31, 48-63."""
    for cpu in range(64):
        core = cpu % 32
        socket = core // 16
        ccx = core // 4
        l3 = f"{ccx * 4}-{ccx * 4 + 3},{ccx * 4 + 32}-{ccx * 4 + 35}"
        base = root / f"devices/system/cpu/cpu{cpu}"
        (base / "topology").mkdir(parents=True)
        (base / "topology/physical_package_id").write_text(f"{socket}\n")
        for index, level, shared in ((0, 1, str(cpu)), (2, 2, str(cpu)), (3, 3, l3)):
            cache = base / f"cache/index{index}"
            cache.mkdir(parents=True)
            (cache / "level").write_text(f"{level}\n")
            (cache / "shared_cpu_list").write_text(shared + "\n")
    if with_pci:
        for bus, node in (("01", 0), ("21", 0), ("81", 1), ("a1", 1)):
            dev = root / f"bus/pci/devices/0000:{bus}:00.0"
            dev.mkdir(parents=True)
            (dev / "numa_node").write_text(f"{node}\n")
            (dev / "local_cpulist").write_text("0-15,32-47\n" if node == 0 else "16-31,48-63\n")


class Parsing(unittest.TestCase):
    def test_cpulists(self):
        self.assertEqual(lanes.parse_cpulist("0-3,8,10-11\n"), {0, 1, 2, 3, 8, 10, 11})
        self.assertEqual(lanes.format_cpulist({0, 1, 2, 3, 8, 10, 11}), "0-3,8,10-11")
        self.assertEqual(lanes.format_cpulist(set()), "")

    def test_vulkaninfo_full(self):
        gpus = lanes.parse_vulkaninfo(VULKANINFO)
        self.assertEqual([g.index for g in gpus], [0, 1, 2, 3])
        self.assertEqual([g.pci for g in gpus], ["0000:01:00.0", "0000:21:00.0", "0000:81:00.0", "0000:a1:00.0"])
        self.assertTrue(all(g.name == "NVIDIA GeForce RTX 3060" for g in gpus))

    def test_vulkaninfo_decimal_pci(self):
        text = GPU_BLOCK.format(i=0, bus="129").replace("0x00000000", "0")
        self.assertEqual(lanes.parse_vulkaninfo(text)[0].pci, "0000:81:00.0")

    def test_vulkaninfo_summary_has_no_pci(self):
        gpus = lanes.parse_vulkaninfo(SUMMARY)
        self.assertEqual(len(gpus), 1)
        self.assertIsNone(gpus[0].pci)

    def test_nvidia_topo(self):
        topo = lanes.parse_nvidia_topo(TOPO, BUS_IDS)
        self.assertEqual(topo["0000:01:00.0"], (lanes.parse_cpulist("0-15,32-47"), 0))
        self.assertEqual(topo["0000:a1:00.0"], (lanes.parse_cpulist("16-31,48-63"), 1))


class Placement(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.sysfs = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def plan(self, allowed=range(64), lanes_n=4, topo=None):
        gpus = lanes.parse_vulkaninfo(VULKANINFO)
        lanes.locate_gpus(gpus, self.sysfs, topo)
        return lanes.plan_lanes(gpus, lanes_n, lanes.read_cpus(self.sysfs, set(allowed)))

    def test_whole_l3_groups_on_the_gpu_socket(self):
        make_sysfs(self.sysfs)
        plans = self.plan()
        cpus = [lanes.format_cpulist(p.cpus) for p in plans]
        # Each socket has 4 L3 groups and 2 lanes: 2 whole groups each.
        self.assertEqual(cpus, ["0-7,32-39", "8-15,40-47", "16-23,48-55", "24-31,56-63"])
        self.assertEqual([p.gpu.numa for p in plans], [0, 0, 1, 1])
        self.assertEqual([p.l3_groups for p in plans], [2, 2, 2, 2])
        self.assertEqual(lanes.pin_command(plans[2], "numactl"),
                         ["numactl", "--physcpubind=16-23,48-55", "--membind=1"])

    def test_nvidia_smi_topology_when_sysfs_has_no_pci(self):
        make_sysfs(self.sysfs, with_pci=False)
        plans = self.plan(topo=lanes.parse_nvidia_topo(TOPO, BUS_IDS))
        self.assertEqual([lanes.format_cpulist(p.cpus) for p in plans],
                         ["0-7,32-39", "8-15,40-47", "16-23,48-55", "24-31,56-63"])
        self.assertEqual([p.gpu.numa for p in plans], [0, 0, 1, 1])

    def test_rented_share_prefers_whole_groups(self):
        make_sysfs(self.sysfs)
        # The container may use cores 0-9 (+ siblings) on socket 0 and 16-25
        # on socket 1: groups 0-3 and 4-7 whole, 8-9 partial.
        allowed = set(range(0, 10)) | set(range(32, 42)) | set(range(16, 26)) | set(range(48, 58))
        plans = self.plan(allowed)
        self.assertEqual([lanes.format_cpulist(p.cpus) for p in plans],
                         ["0-3,32-35", "4-7,36-39", "16-19,48-51", "20-23,52-55"])

    def test_more_lanes_than_groups_share_groups(self):
        make_sysfs(self.sysfs)
        plans = self.plan(allowed=set(range(0, 4)) | set(range(32, 36)) | set(range(16, 20)) | set(range(48, 52)))
        self.assertEqual([lanes.format_cpulist(p.cpus) for p in plans],
                         ["0-3,32-35", "0-3,32-35", "16-19,48-51", "16-19,48-51"])

    def test_unknown_locality_uses_every_allowed_cpu(self):
        make_sysfs(self.sysfs, with_pci=False)
        plans = self.plan(lanes_n=2)
        # Both lanes on "all sockets": 8 groups split 4 and 4.
        self.assertEqual([p.l3_groups for p in plans], [4, 4])
        self.assertFalse(plans[0].cpus & plans[1].cpus)


FAKE_RUN = r"""#!/usr/bin/env bash
# Stand-in for linux/run.sh: lane behaviour by Vulkan device.
if [[ $1 == --config ]]; then mkdir -p "$WINEPREFIX/drive_c"; echo prefix-ready; exit 0; fi
log=$LARP_LOG_FILE
echo "args: $*" >> "$log"
echo "device=$VKD3D_VULKAN_DEVICE host=$LARP_HOST capture=$LARP_CAPTURE" >> "$log"
case $VKD3D_VULKAN_DEVICE in
    0) while :; do echo "frame" >> "$log"; sleep 0.2; done ;;
    1) echo "thread 'main' panicked at src/main.rs:1:1" >&2; exit 3 ;;
    2) echo "present failed: DXGI_ERROR_DEVICE_REMOVED" >> "$log"; sleep 30 ;;
    3) exec sleep 30 ;;
esac
"""


class LaneRun(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.sysfs = self.dir / "sys"
        make_sysfs(self.sysfs)
        (self.dir / "vulkaninfo.txt").write_text(VULKANINFO)
        self.build = self.dir / "build"
        (self.build / "linux").mkdir(parents=True)
        (self.build / "linux/run.sh").write_text(FAKE_RUN)
        self.game = self.dir / "game"
        self.game.mkdir()
        self.last_job = self.dir / "last_job"
        self._last_job = lanes.LAST_JOB
        lanes.LAST_JOB = self.last_job

    def tearDown(self):
        lanes.LAST_JOB = self._last_job
        self.tmp.cleanup()

    def common(self):
        return ["--sysfs", str(self.sysfs), "--vulkaninfo", str(self.dir / "vulkaninfo.txt"), "--cpus", "0-63",
                "--build", str(self.build), "--game", str(self.game), "--state", str(self.dir / "state"),
                "--results", str(self.dir / "results")]

    def main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = lanes.main([*self.common(), *args])
        return code, out.getvalue(), err.getvalue()

    def test_plan(self):
        code, out, _ = self.main("--plan")
        self.assertEqual(code, 0)
        plan = json.loads(out)
        self.assertEqual([p["cpus"] for p in plan], ["0-7,32-39", "8-15,40-47", "16-23,48-55", "24-31,56-63"])

    def test_dry_run_commands(self):
        code, out, _ = self.main("--dry-run", "--", "--console", "series-x")
        self.assertEqual(code, 0)
        runs = [json.loads(line) for line in out.splitlines()]
        self.assertEqual([r["env"]["VKD3D_VULKAN_DEVICE"] for r in runs], ["0", "1", "2", "3"])
        self.assertEqual(len({r["env"]["WINEPREFIX"] for r in runs}), 4)
        self.assertEqual(len({r["env"]["LARP_LINUX_CACHE"] for r in runs}), 4)
        cmd = runs[3]["cmd"]
        self.assertEqual(cmd[:3], ["numactl", "--physcpubind=24-31,56-63", "--membind=1"])
        self.assertEqual(cmd[3:6], ["gamescope", "--backend", "headless"])
        self.assertEqual(cmd[-6:], ["bash", str(self.build / "linux/run.sh"), str(self.game), "--", "--console", "series-x"])
        self.assertTrue(runs[0]["env"]["LARP_CAPTURE"].startswith("Z:\\"))
        self.assertFalse((self.dir / "results").exists())
        self.assertFalse(self.last_job.exists())

    def test_lanes_pass_crash_lose_the_device_and_hang(self):
        code, out, err = self.main("--display", "none", "--no-pin", "--duration", "6", "--hang-timeout", "2",
                                   "--stagger", "0.1", "--poll", "0.1")
        self.assertEqual(code, 1, err)
        self.assertTrue(self.last_job.exists())
        [stamp] = list((self.dir / "results").iterdir())
        summary = json.loads((stamp / "round0/summary.json").read_text())
        status = {s["lane"]: s["status"] for s in summary}
        self.assertEqual(status, {0: "pass", 1: "crash", 2: "device-lost", 3: "hang"}, json.dumps(summary, indent=1))
        self.assertIn("DXGI_ERROR_DEVICE_REMOVED", summary[2]["reason"])
        self.assertEqual(summary[1]["exit_code"], 3)
        lane0 = stamp / "round0/lane0"
        self.assertIn("args: " + str(self.game) + " -- --console series-s", (lane0 / "vodka.log").read_text())
        self.assertTrue((lane0 / "prefix-setup.log").exists())
        self.assertTrue((self.dir / "state/lane0/prefix/drive_c").is_dir())
        # Every lane process is gone, including the hung and device-lost ones.
        self.assertEqual(self.lane_procs_left(), [])

    def lane_procs_left(self):
        marker = f"LARP_LINUX_DATA={self.dir}".encode()
        left = []
        for entry in Path("/proc").iterdir():
            try:
                if entry.name.isdigit() and marker in (entry / "environ").read_bytes():
                    left.append(entry.name)
            except OSError:
                pass
        return left

    def test_children_of_an_exited_launcher_are_stopped(self):
        # The launcher exits while a Wine-like child keeps running.
        (self.build / "linux/run.sh").write_text(
            '#!/usr/bin/env bash\n[[ $1 == --config ]] && { mkdir -p "$WINEPREFIX/drive_c"; exit 0; }\n'
            'sleep 60 &\necho started >> "$LARP_LOG_FILE"\nexit 0\n'
        )
        code, _, err = self.main("--lanes", "1", "--display", "none", "--no-pin", "--duration", "5",
                                 "--stagger", "0", "--poll", "0.1")
        self.assertEqual(code, 1, err)
        [stamp] = list((self.dir / "results").iterdir())
        self.assertEqual(json.loads((stamp / "round0/summary.json").read_text())[0]["status"], "exited")
        self.assertEqual(self.lane_procs_left(), [])

    def test_a_message_split_across_reads_is_matched(self):
        out = self.dir / "lane"
        out.mkdir()
        lane = lanes.Lane(0, lanes.Gpu(0, "gpu"), set(), [0], 0)
        run = lanes.Run(lane, self.build, out, [], {}, "token", status="running")
        log = out / "vodka.log"
        log.write_text("frame 1\npresent failed: DXGI_ERROR_DEVICE_")
        lanes.scan_logs(run)
        self.assertEqual(run.status, "running")
        with log.open("a") as f:
            f.write("REMOVED\n")
        lanes.scan_logs(run)
        self.assertEqual(run.status, "device-lost")
        self.assertIn("present failed: DXGI_ERROR_DEVICE_REMOVED", run.reason)

    def test_an_unfinished_last_line_is_read_at_the_end(self):
        out = self.dir / "lane"
        out.mkdir()
        lane = lanes.Lane(0, lanes.Gpu(0, "gpu"), set(), [0], 0)
        run = lanes.Run(lane, self.build, out, [], {}, "token", status="running")
        (out / "console.log").write_text("thread 'main' panicked at src/main.rs:1:1")
        lanes.scan_logs(run)
        self.assertEqual(run.status, "running")
        lanes.scan_logs(run, final=True)
        self.assertEqual(run.status, "crash")

    def test_one_run_at_a_time(self):
        state = self.dir / "state"
        state.mkdir()
        import fcntl
        with (state / "lanes.lock").open("w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            code, _, err = self.main("--display", "none", "--no-pin")
        self.assertEqual(code, 2)
        self.assertIn("in progress", err)


if __name__ == "__main__":
    unittest.main()
