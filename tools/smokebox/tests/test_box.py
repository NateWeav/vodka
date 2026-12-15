"""box.py against a fake vastai CLI (fake_vastai.py)."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
BOX = HERE.parent / "box.py"
sys.path.insert(0, str(HERE.parent))

import box  # noqa: E402

STOPPED = {"actual_status": "exited", "intended_status": "stopped", "cur_state": "stopped"}
SCHEDULING = {"actual_status": "exited", "intended_status": "running", "cur_state": "stopped",
              "next_state": "running", "status_msg": "Scheduling: waiting for GPUs"}
LOADING = {"actual_status": "loading", "intended_status": "running"}
RUNNING = {"actual_status": "running", "intended_status": "running", "num_gpus": 4,
           "gpu_name": "RTX 3060", "dph_total": 0.42, "ssh_host": "ssh5.vast.ai", "ssh_port": 12345}
OFFER = {"id": 9, "num_gpus": 4, "gpu_name": "RTX 3060", "dph_total": 0.4, "reliability2": 0.995}


class BoxCli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.scenario = self.dir / "scenario.json"
        self.log = self.dir / "calls.log"
        self.state = self.dir / "state/instance.json"
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.dir),
            "SMOKEBOX_VASTAI": f"{sys.executable} {HERE / 'fake_vastai.py'}",
            "FAKE_VASTAI_SCENARIO": str(self.scenario),
            "FAKE_VASTAI_LOG": str(self.log),
            "SMOKEBOX_STATE": str(self.state),
            "SMOKEBOX_POLL_SECONDS": "0.01",
            "SMOKEBOX_SCHEDULING_TIMEOUT": "0.2",
            "SMOKEBOX_UP_TIMEOUT": "5",
            "SMOKEBOX_DOWN_TIMEOUT": "5",
            "SMOKEBOX_IMAGE": "example/smokebox:latest",
            "TS_AUTHKEY": "tskey-auth-test",
            "SMOKEBOX_GAME_URL": "https://bucket.example/game.tar.zst?sig=abc&exp=1",
        }

    def tearDown(self):
        self.tmp.cleanup()

    def given(self, instances, saved=100, **extra):
        sc = {"instances": {str(k): {"label": "vodka-smokebox", "states": v} for k, v in instances.items()}}
        sc.update(extra)
        self.scenario.write_text(json.dumps(sc))
        if saved is not None:
            self.state.parent.mkdir(parents=True, exist_ok=True)
            self.state.write_text(json.dumps({"id": saved}))

    def box(self, *args, env=None):
        run = subprocess.run([sys.executable, str(BOX), *args], capture_output=True, text=True,
                             env={**self.env, **(env or {})}, timeout=60)
        return run

    def calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def verbs(self):
        return [" ".join(c[:2]) for c in self.calls()]

    def test_up_when_running_does_nothing(self):
        self.given({100: [RUNNING]})
        run = self.box("up", "--json")
        self.assertEqual(run.returncode, 0, run.stderr)
        out = json.loads(run.stdout)
        self.assertEqual((out["id"], out["state"], out["created"]), (100, "running", False))
        self.assertNotIn("start instance", self.verbs())

    def test_up_starts_and_waits_until_running(self):
        self.given({100: [STOPPED, LOADING, LOADING, RUNNING]})
        run = self.box("up")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("state=running", run.stdout)
        self.assertIn("start instance", self.verbs())
        self.assertNotIn("create instance", self.verbs())

    def test_up_falls_back_when_scheduling_persists(self):
        self.given({100: [STOPPED, SCHEDULING]}, offers=[OFFER],
                   create={"success": True, "new_contract": 200}, new_states=[LOADING, RUNNING])
        run = self.box("up", "--json")
        self.assertEqual(run.returncode, 0, run.stderr)
        out = json.loads(run.stdout)
        self.assertEqual((out["id"], out["created"], out["replaced"]), (200, True, 100))
        verbs = self.verbs()
        self.assertLess(verbs.index("start instance"), verbs.index("stop instance"))
        self.assertLess(verbs.index("stop instance"), verbs.index("search offers"))
        self.assertNotIn("destroy instance", verbs)
        search = next(c for c in self.calls() if c[:2] == ["search", "offers"])
        self.assertIn("gpu_name=RTX_3060", search[2])
        self.assertIn("reliability>0.99", search[2])
        create = next(c for c in self.calls() if c[:2] == ["create", "instance"])
        self.assertEqual(create[2], "9")
        opt = lambda name: create[create.index(name) + 1]  # noqa: E731
        self.assertEqual(opt("--image"), "example/smokebox:latest")
        self.assertTrue(opt("--onstart").endswith("bootstrap.sh"))
        self.assertEqual(opt("--label"), "vodka-smokebox")
        self.assertIn("-e NVIDIA_DRIVER_CAPABILITIES=all", opt("--env"))
        self.assertIn("-e TS_AUTHKEY=tskey-auth-test", opt("--env"))
        saved = json.loads(self.state.read_text())
        self.assertEqual(saved, {"id": 200, "stopped_not_destroyed": [100]})
        self.assertIn("still bills for storage", run.stderr)

    def test_up_without_fallback_stops_and_fails(self):
        self.given({100: [STOPPED, SCHEDULING]}, offers=[OFFER])
        run = self.box("up", "--no-fallback", "--json")
        self.assertEqual(run.returncode, 1)
        self.assertIn("error", json.loads(run.stdout))
        self.assertIn("stop instance", self.verbs())
        self.assertNotIn("create instance", self.verbs())

    def test_fallback_needs_an_image(self):
        self.given({100: [STOPPED, SCHEDULING]}, offers=[OFFER])
        run = self.box("up", env={"SMOKEBOX_IMAGE": ""})
        self.assertEqual(run.returncode, 2)
        self.assertIn("SMOKEBOX_IMAGE", run.stderr)

    def test_no_offers_is_an_error(self):
        self.given({100: [STOPPED, SCHEDULING]}, offers=[])
        run = self.box("up")
        self.assertEqual(run.returncode, 1)
        self.assertIn("no offers", run.stderr)

    def test_up_without_saved_instance_rents_one(self):
        self.given({}, saved=None, offers=[OFFER], create={"success": True, "new_contract": 300})
        run = self.box("up", "--json")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout)["id"], 300)
        self.assertEqual(json.loads(self.state.read_text())["id"], 300)

    def test_instance_id_env_overrides_state(self):
        self.given({100: [STOPPED], 555: [RUNNING]})
        run = self.box("status", "--json", env={"SMOKEBOX_INSTANCE_ID": "555"})
        self.assertEqual(json.loads(run.stdout)["id"], 555)

    def test_down_stops_a_running_box(self):
        self.given({100: [RUNNING]})
        run = self.box("down", "--wait")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.strip(), "stopped: 100")
        self.assertIn("stop instance", self.verbs())

    def test_down_leaves_a_stopped_box_alone(self):
        self.given({100: [STOPPED]})
        run = self.box("down")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertNotIn("stop instance", self.verbs())

    def test_down_all_stops_every_labelled_box(self):
        sc = {"instances": {
            "100": {"label": "vodka-smokebox", "states": [RUNNING]},
            "200": {"label": "vodka-smokebox", "states": [LOADING]},
            "300": {"label": "someone-else", "states": [RUNNING]},
            "400": {"label": "vodka-smokebox", "states": [STOPPED]},
        }}
        self.scenario.write_text(json.dumps(sc))
        self.state.parent.mkdir(parents=True)
        self.state.write_text(json.dumps({"id": 100}))
        run = self.box("down", "--all", "--json")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(sorted(json.loads(run.stdout)["stopped"]), [100, 200])
        stopped = [c[2] for c in self.calls() if c[:2] == ["stop", "instance"]]
        self.assertEqual(sorted(stopped), ["100", "200"])

    def test_status(self):
        self.given({100: [RUNNING]})
        run = self.box("status", "--json")
        out = json.loads(run.stdout)
        self.assertEqual(out["state"], "running")
        self.assertEqual(out["ssh"], "ssh5.vast.ai:12345")
        self.assertEqual(out["gpus"], "4x RTX 3060")

    def test_status_without_instance_is_a_config_error(self):
        self.given({}, saved=None)
        self.assertEqual(self.box("status").returncode, 2)


class Classify(unittest.TestCase):
    def test_states(self):
        self.assertEqual(box.classify(None), "missing")
        self.assertEqual(box.classify(RUNNING), "running")
        self.assertEqual(box.classify(STOPPED), "stopped")
        self.assertEqual(box.classify(SCHEDULING), "scheduling")
        self.assertEqual(box.classify({"actual_status": "scheduling"}), "scheduling")
        self.assertEqual(box.classify({"actual_status": "exited", "intended_status": "running"}), "scheduling")
        self.assertEqual(box.classify(LOADING), "loading")
        self.assertEqual(box.classify({"actual_status": "running", "intended_status": "stopped"}), "stopping")

    def test_env_refuses_values_vast_cannot_carry(self):
        old = dict(os.environ)
        try:
            os.environ["TS_AUTHKEY"] = "has space"
            with self.assertRaises(box.ConfigError):
                box.instance_env()
        finally:
            os.environ.clear()
            os.environ.update(old)


if __name__ == "__main__":
    unittest.main()
