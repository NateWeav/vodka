"""watchdog.sh, onstart.sh and bootstrap.sh with fake vastai, vulkaninfo and curl."""

import os
import signal
import subprocess
import tarfile
import tempfile
import time
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent.parent

FAKE_VASTAI = '#!/usr/bin/env bash\necho "$*" >> "$FAKE_LOG"\n'
GPU_SUMMARY = """#!/usr/bin/env bash
cat <<'EOF'
Devices:
========
GPU0:
\tdeviceType         = PHYSICAL_DEVICE_TYPE_DISCRETE_GPU
\tdeviceName         = NVIDIA GeForce RTX 3060
GPU1:
\tdeviceType         = PHYSICAL_DEVICE_TYPE_DISCRETE_GPU
\tdeviceName         = NVIDIA GeForce RTX 3060
EOF
"""
CPU_ONLY = """#!/usr/bin/env bash
printf 'GPU0:\\n\\tdeviceType         = PHYSICAL_DEVICE_TYPE_CPU\\n\\tdeviceName         = llvmpipe (LLVM 17)\\n'
"""
FAKE_WATCHDOG = '#!/usr/bin/env bash\necho started >> "$FAKE_LOG.watchdog"\nsleep 60\n'


class ShellCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        self.log = self.dir / "calls.log"
        self.write_bin("vastai", FAKE_VASTAI)
        self.procs = []
        self.env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "HOME": str(self.dir),
            "FAKE_LOG": str(self.log),
            "SMOKEBOX_ENV_FILE": str(self.dir / "smokebox.env"),
            "SMOKEBOX_LAST_JOB": str(self.dir / "last_job"),
        }

    def tearDown(self):
        # Stop anything the scripts left running (the fake watchdog).
        for pidfile in self.dir.rglob("*.pid"):
            try:
                os.killpg(int(pidfile.read_text()), signal.SIGKILL)
            except (ValueError, ProcessLookupError, PermissionError):
                pass
        for proc in self.procs:
            proc.kill()
            proc.wait()
        self.tmp.cleanup()

    def write_bin(self, name, text):
        path = self.bin / name
        path.write_text(text)
        path.chmod(0o755)

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def run_script(self, script, *args, env=None, timeout=60):
        return subprocess.run(["bash", str(TOOLS / script), *args], capture_output=True, text=True,
                              env={**self.env, **(env or {})}, timeout=timeout)


class Watchdog(ShellCase):
    def once(self, age_minutes, busy=False, **env):
        last_job = self.dir / "last_job"
        last_job.touch()
        stamp = time.time() - age_minutes * 60
        os.utime(last_job, (stamp, stamp))
        pattern = f"smokebox-busy-{os.getpid()}-{id(self)}"
        if busy:
            self.procs.append(subprocess.Popen(["bash", "-c", f"exec -a {pattern} sleep 30"]))
            for _ in range(100):
                if subprocess.run(["pgrep", "-f", pattern], capture_output=True).returncode == 0:
                    break
                time.sleep(0.05)
        base = {"CONTAINER_ID": "4242", "CONTAINER_API_KEY": "per-instance-key", "SMOKEBOX_BUSY_PATTERN": pattern}
        return self.run_script("watchdog.sh", "--once", env={**base, **env})

    def test_recent_job_keeps_the_box(self):
        run = self.once(5)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.calls(), [])

    def test_idle_box_is_stopped_with_the_instance_key(self):
        run = self.once(25)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.calls(), ["stop instance 4242 --api-key per-instance-key"])
        self.assertIn("stopping instance 4242", run.stdout)

    def test_running_job_keeps_the_box(self):
        run = self.once(25, busy=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(self.calls(), [])

    def test_idle_minutes_is_configurable(self):
        self.once(5, SMOKEBOX_IDLE_MINUTES="3")
        self.assertEqual(len(self.calls()), 1)

    def test_missing_marker_starts_the_clock(self):
        run = self.run_script("watchdog.sh", "--once", env={
            "CONTAINER_ID": "1", "CONTAINER_API_KEY": "k", "SMOKEBOX_BUSY_PATTERN": f"no-such-process-{os.getpid()}"})
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertTrue((self.dir / "last_job").exists())
        self.assertEqual(self.calls(), [])

    def test_default_pattern_matches_lane_runs_only(self):
        pattern = subprocess.run(
            ["bash", "-c", f"source <(sed -n '/^busy_pattern=/p' {TOOLS / 'watchdog.sh'}); echo \"$busy_pattern\""],
            capture_output=True, text=True, env={"PATH": os.environ["PATH"]}).stdout.strip()
        import re
        busy = re.compile(pattern)
        for cmdline in ("python3 /opt/smokebox/lanes.py --build x", "/usr/bin/python3.12 lanes.py",
                        "Z:\\builds\\x\\vodka.exe run Z:\\game"):
            self.assertTrue(busy.search(cmdline), cmdline)
        for cmdline in ("vim /opt/smokebox/lanes.py", "less lanes.py.log", "bash -c touch lanes.py"):
            self.assertFalse(busy.search(cmdline), cmdline)

    def test_without_instance_key_it_says_so(self):
        run = self.once(25, CONTAINER_API_KEY="")
        self.assertEqual(self.calls(), [])
        self.assertIn("cannot stop this box", run.stdout)


class Onstart(ShellCase):
    def setUp(self):
        super().setUp()
        self.root = self.dir / "smokebox"
        self.state = self.dir / "run"
        self.write_bin("vulkaninfo", GPU_SUMMARY)
        self.write_bin("fake-watchdog", FAKE_WATCHDOG)
        self.env.update({
            "SMOKEBOX_ROOT": str(self.root),
            "SMOKEBOX_STATE_DIR": str(self.state),
            "SMOKEBOX_APT": "0",
            "SMOKEBOX_WATCHDOG_SCRIPT": str(self.bin / "fake-watchdog"),
            "CONTAINER_ID": "4242",
            "CONTAINER_API_KEY": "k",
        })
        # A game image: a tar of one folder's contents.
        src = self.dir / "src"
        src.mkdir()
        (src / "game_scarlett_master.exe").write_bytes(b"MZ fake")
        self.image = self.dir / "game.tar.gz"
        with tarfile.open(self.image, "w:gz") as tar:
            tar.add(src / "game_scarlett_master.exe", arcname="game_scarlett_master.exe")

    def onstart(self, **env):
        return self.run_script("onstart.sh", env=env)

    def watchdog_starts(self):
        path = Path(f"{self.log}.watchdog")
        for _ in range(50):
            if path.exists():
                return len(path.read_text().splitlines())
            time.sleep(0.1)
        return 0

    def test_fresh_box_downloads_then_restart_skips(self):
        url = self.image.as_uri()
        run = self.onstart(SMOKEBOX_GAME_URL=url)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        game = self.root / "game"
        self.assertEqual((game / "game_scarlett_master.exe").read_bytes(), b"MZ fake")
        self.assertTrue((game / ".smokebox-complete").exists())
        self.assertTrue((self.state / "ready").exists())
        self.assertNotIn(url, run.stdout)
        self.assertIn("Vulkan sees 2 GPU(s)", run.stdout)
        self.assertEqual(self.watchdog_starts(), 1)
        # A restart: the image is on disk, the URL may be gone, the watchdog
        # is already running.
        self.image.unlink()
        run = self.onstart(SMOKEBOX_GAME_URL=url)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("game image present", run.stdout)
        self.assertIn("watchdog already running", run.stdout)
        self.assertEqual(self.watchdog_starts(), 1)

    def test_checksum_mismatch_fails(self):
        run = self.onstart(SMOKEBOX_GAME_URL=self.image.as_uri(), SMOKEBOX_GAME_SHA256="0" * 64)
        self.assertEqual(run.returncode, 1)
        self.assertIn("checksum mismatch", (self.state / "failed").read_text())
        self.assertFalse((self.root / "game/.smokebox-complete").exists())

    def test_no_vulkan_gpu_fails_loudly_but_watchdog_runs(self):
        self.write_bin("vulkaninfo", CPU_ONLY)
        run = self.onstart(SMOKEBOX_GAME_URL=self.image.as_uri())
        self.assertEqual(run.returncode, 1)
        self.assertIn("FATAL: no Vulkan graphics device", run.stdout)
        self.assertIn("llvmpipe", (self.state / "failed").read_text())
        self.assertFalse((self.root / "game").exists())
        self.assertEqual(self.watchdog_starts(), 1)

    def test_fewer_gpus_than_expected_fails(self):
        run = self.onstart(SMOKEBOX_GAME_URL=self.image.as_uri(), SMOKEBOX_EXPECT_GPUS="4")
        self.assertEqual(run.returncode, 1)
        self.assertIn("Vulkan sees 2 GPUs, expected 4", run.stdout)

    def test_missing_game_url_on_a_fresh_box_fails(self):
        run = self.onstart()
        self.assertEqual(run.returncode, 1)
        self.assertIn("SMOKEBOX_GAME_URL is unset", run.stdout)

    def test_boot_resets_the_idle_clock(self):
        last_job = self.dir / "last_job"
        last_job.touch()
        os.utime(last_job, (0, 0))
        self.onstart(SMOKEBOX_GAME_URL=self.image.as_uri())
        self.assertGreater(last_job.stat().st_mtime, time.time() - 60)


class Bootstrap(ShellCase):
    def test_fetches_tools_once_and_keeps_secrets_out_of_the_env_file(self):
        # A GitHub-style archive of the repository with the tools in it.
        archive = self.dir / "repo.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            for path in TOOLS.glob("*"):
                if path.suffix in (".sh", ".py"):
                    tar.add(path, arcname=f"vodka-main/tools/smokebox/{path.name}")
        tools = self.dir / "opt"
        # onstart.sh then fails fast (no game URL); only the bootstrap matters.
        env = {
            "SMOKEBOX_TOOLS_URL": archive.as_uri(),
            "SMOKEBOX_TOOLS_DIR": str(tools),
            "SMOKEBOX_ROOT": str(self.dir / "smokebox"),
            "SMOKEBOX_STATE_DIR": str(self.dir / "run"),
            "SMOKEBOX_APT": "0",
            "SMOKEBOX_WATCHDOG_SCRIPT": "/bin/true",
            "TS_AUTHKEY": "",
            "SMOKEBOX_GAME_URL": "https://bucket.example/secret-signature",
            "SMOKEBOX_TS_HOSTNAME": "lane box",
            "CONTAINER_API_KEY": "per-instance-key",
        }
        self.write_bin("vulkaninfo", CPU_ONLY)
        self.run_script("bootstrap.sh", env=env)
        self.assertTrue((tools / "onstart.sh").is_file())
        self.assertTrue((tools / "lanes.py").is_file())
        saved = (self.dir / "smokebox.env").read_text()
        self.assertNotIn("secret-signature", saved)
        self.assertIn("export SMOKEBOX_TS_HOSTNAME=lane\\ box", saved)
        self.assertIn("CONTAINER_API_KEY", saved)
        self.assertEqual(oct((self.dir / "smokebox.env").stat().st_mode & 0o777), "0o600")
        # Second boot: the archive is gone, the tools on disk are used.
        archive.unlink()
        run = self.run_script("bootstrap.sh", env=env)
        self.assertNotIn("curl", run.stderr)


if __name__ == "__main__":
    unittest.main()
