#!/usr/bin/env python3
"""Smokebox controller: start, stop and inspect the Vast smoke-test box.

    box.py up [--no-fallback] [--json]
    box.py down [--wait] [--all] [--json]
    box.py status [--json]

`up` starts the saved instance and waits until it runs. A stopped Vast
instance only restarts if its machine still has the GPUs free; otherwise it
sits in SCHEDULING. After SMOKEBOX_SCHEDULING_TIMEOUT seconds of that, `up`
stops it again (it is kept, not destroyed) and rents a fresh box from
`vastai search offers` with the same image and onstart script, then saves the
new instance id. `down --all` stops every instance with the smokebox label;
the nightly hard-stop timer uses it.

Progress goes to stderr, the result to stdout (one line, or JSON with
--json), and the exit status is 0 on success, 1 on failure, 2 on bad
configuration, so a bot can wrap it. Configuration is environment only (see
README.md); the Vast API key is the vastai CLI's own (`vastai set api-key`).
Only the Python standard library is used.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent

# Variables copied from this environment into a newly created box.
FORWARD = (
    "TS_AUTHKEY",
    "SMOKEBOX_GAME_URL",
    "SMOKEBOX_GAME_SHA256",
    "SMOKEBOX_TOOLS_URL",
    "SMOKEBOX_TOOLS_REF",
    "SMOKEBOX_TOOLS_SHA256",
    "SMOKEBOX_TS_HOSTNAME",
    "SMOKEBOX_EXPECT_GPUS",
    "SMOKEBOX_IDLE_MINUTES",
)


class BoxError(Exception):
    code = 1


class ConfigError(BoxError):
    code = 2


def env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name, "")
    return value if value != "" else default


def log(message: str) -> None:
    print(f"box: {message}", file=sys.stderr, flush=True)


class Config:
    def __init__(self) -> None:
        self.vastai = shlex.split(env("SMOKEBOX_VASTAI", "vastai"))
        self.state = Path(env("SMOKEBOX_STATE", str(Path.home() / ".local/state/smokebox/instance.json")))
        self.poll = float(env("SMOKEBOX_POLL_SECONDS", "10"))
        self.scheduling_timeout = float(env("SMOKEBOX_SCHEDULING_TIMEOUT", "120"))
        self.up_timeout = float(env("SMOKEBOX_UP_TIMEOUT", "900"))
        self.down_timeout = float(env("SMOKEBOX_DOWN_TIMEOUT", "300"))
        self.query = env(
            "SMOKEBOX_OFFER_QUERY",
            "num_gpus=4 gpu_name=RTX_3060 verified=true reliability>0.99 rentable=true",
        )
        self.order = env("SMOKEBOX_OFFER_ORDER", "dph_total")
        self.image = env("SMOKEBOX_IMAGE")
        self.disk = env("SMOKEBOX_DISK_GB", "200")
        self.onstart = Path(env("SMOKEBOX_ONSTART", str(HERE / "bootstrap.sh")))
        self.create_args = shlex.split(env("SMOKEBOX_CREATE_ARGS", "--ssh --direct"))
        self.label = env("SMOKEBOX_LABEL", "vodka-smokebox")

    def instance_id(self) -> int | None:
        explicit = env("SMOKEBOX_INSTANCE_ID")
        if explicit:
            return int(explicit)
        try:
            return int(json.loads(self.state.read_text())["id"])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def save_id(self, new: int, replaced: int | None) -> None:
        try:
            old = json.loads(self.state.read_text())
        except (OSError, ValueError):
            old = {}
        kept = [i for i in old.get("stopped_not_destroyed", []) if i != new]
        if replaced is not None and replaced not in kept:
            kept.append(replaced)
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_text(json.dumps({"id": new, "stopped_not_destroyed": kept}, indent=1) + "\n")
        if env("SMOKEBOX_INSTANCE_ID"):
            log(f"SMOKEBOX_INSTANCE_ID overrides the saved id; set it to {new} to use the new box")


# --- vastai -----------------------------------------------------------------


def vastai(cfg: Config, *args: str, raw: bool = True):
    cmd = [*cfg.vastai, *args] + (["--raw"] if raw else [])
    try:
        run = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    except FileNotFoundError:
        raise ConfigError(f"{cfg.vastai[0]} not found; install it with `pip install vastai`")
    except subprocess.TimeoutExpired:
        raise BoxError(f"`vastai {' '.join(args)}` timed out")
    if run.returncode != 0:
        raise BoxError(f"`vastai {' '.join(args)}` failed: {(run.stderr or run.stdout).strip()[:500]}")
    if not raw:
        return run.stdout.strip()
    text = run.stdout
    starts = [i for i in (text.find("{"), text.find("[")) if i >= 0]
    if not starts:
        raise BoxError(f"`vastai {' '.join(args)}` returned no JSON: {text.strip()[:500]}")
    try:
        return json.loads(text[min(starts):])
    except ValueError as e:
        raise BoxError(f"`vastai {' '.join(args)}` returned bad JSON: {e}")


def show(cfg: Config, instance: int) -> dict | None:
    info = vastai(cfg, "show", "instance", str(instance))
    if not isinstance(info, dict) or info.get("instances", info) is None:
        return None
    return info


def classify(info: dict | None) -> str:
    """One of: missing, running, scheduling, loading, stopping, stopped.

    Vast reports a start that waits for the machine's GPUs as "scheduling"
    in one of these fields, depending on the API version; an instance that
    should run but has not begun loading counts as scheduling too.
    """
    if info is None:
        return "missing"
    fields = {k: str(info.get(k) or "").lower() for k in
              ("actual_status", "intended_status", "cur_state", "next_state", "status_msg")}
    actual, intended = fields["actual_status"], fields["intended_status"]
    if actual == "running" and intended != "stopped":
        return "running"
    if any("schedul" in v for v in fields.values()):
        return "scheduling"
    if intended == "running" or fields["next_state"] == "running":
        if actual in ("loading", "created", "starting", "pulling"):
            return "loading"
        return "scheduling"
    if actual == "running":
        return "stopping"
    return "stopped"


def summary(instance: int | None, info: dict | None) -> dict:
    out = {"id": instance, "state": classify(info)}
    if info:
        out.update({
            "actual_status": info.get("actual_status"),
            "gpus": f"{info.get('num_gpus', '?')}x {info.get('gpu_name', '?')}",
            "dph_total": info.get("dph_total"),
            "ssh": f"{info['ssh_host']}:{info['ssh_port']}" if info.get("ssh_host") else None,
            "label": info.get("label"),
            "status_msg": (info.get("status_msg") or "").strip()[:200] or None,
        })
    return out


# --- commands -----------------------------------------------------------------


def wait_running(cfg: Config, instance: int, scheduling_timeout: float | None) -> tuple[str, dict | None]:
    """Poll until running. Returns ("running", info), or ("scheduling", info)
    when it was still waiting for its GPUs after the scheduling timeout."""
    start = time.monotonic()
    last = None
    while True:
        info = show(cfg, instance)
        state = classify(info)
        if state != last:
            log(f"instance {instance}: {state}" + (f" ({info.get('status_msg', '').strip()[:120]})"
                                                    if info and info.get("status_msg") else ""))
            last = state
        elapsed = time.monotonic() - start
        if state == "running":
            return state, info
        if state == "missing":
            raise BoxError(f"instance {instance} no longer exists")
        if scheduling_timeout is not None and state == "scheduling" and elapsed >= scheduling_timeout:
            return state, info
        if elapsed >= cfg.up_timeout:
            raise BoxError(f"instance {instance} not running after {cfg.up_timeout:.0f} s (last state {state})")
        time.sleep(cfg.poll)


def instance_env() -> str:
    pairs = ["NVIDIA_DRIVER_CAPABILITIES=all"]  # Vulkan needs the graphics libraries
    for name in FORWARD:
        value = env(name)
        if value is None:
            continue
        if any(c in value for c in " \t\n'\"\\"):
            raise ConfigError(f"{name} contains whitespace, quotes or backslashes; Vast's --env cannot carry it")
        pairs.append(f"{name}={value}")
    return " ".join(f"-e {p}" for p in pairs)


def create_fallback(cfg: Config, replaced: int | None) -> tuple[int, dict | None]:
    if not cfg.image:
        raise ConfigError("SMOKEBOX_IMAGE is unset; it is needed to rent a replacement box")
    if not cfg.onstart.is_file():
        raise ConfigError(f"onstart script {cfg.onstart} not found")
    offers = vastai(cfg, "search", "offers", cfg.query, "-o", cfg.order)
    if not isinstance(offers, list) or not offers:
        raise BoxError(f"no offers match {cfg.query!r}")
    offer = offers[0]
    log(f"renting offer {offer.get('id')}: {offer.get('num_gpus')}x {offer.get('gpu_name')}, "
        f"${offer.get('dph_total', 0):.3f}/h, reliability {offer.get('reliability2', offer.get('reliability'))}")
    made = vastai(
        cfg, "create", "instance", str(offer["id"]),
        "--image", cfg.image, "--disk", str(cfg.disk), "--label", cfg.label,
        "--onstart", str(cfg.onstart), "--env", instance_env(), *cfg.create_args,
    )
    new = made.get("new_contract") if isinstance(made, dict) else None
    if not made.get("success") or not new:
        raise BoxError(f"create instance failed: {json.dumps(made)[:500]}")
    new = int(new)
    cfg.save_id(new, replaced)
    log(f"created instance {new}; a fresh box downloads the game image on first boot")
    if replaced is not None:
        log(f"instance {replaced} is stopped, not destroyed: it still bills for storage. "
            f"Destroy it with `vastai destroy instance {replaced}` once it is no longer needed")
    state, info = wait_running(cfg, new, None)
    return new, info


def cmd_up(cfg: Config, args) -> dict:
    instance = cfg.instance_id()
    if instance is None:
        if args.no_fallback:
            raise ConfigError("no instance id: set SMOKEBOX_INSTANCE_ID or run without --no-fallback")
        log("no saved instance; renting one")
        new, info = create_fallback(cfg, None)
        return {**summary(new, info), "created": True}
    info = show(cfg, instance)
    if classify(info) == "running":
        log(f"instance {instance} already running")
        return {**summary(instance, info), "created": False}
    if info is None:
        if args.no_fallback:
            raise BoxError(f"instance {instance} no longer exists")
        log(f"instance {instance} no longer exists; renting a replacement")
        new, info = create_fallback(cfg, None)
        return {**summary(new, info), "created": True, "replaced": instance}
    log(f"starting instance {instance}")
    vastai(cfg, "start", "instance", str(instance), raw=False)
    state, info = wait_running(cfg, instance, cfg.scheduling_timeout)
    if state == "running":
        return {**summary(instance, info), "created": False}
    log(f"instance {instance} still scheduling after {cfg.scheduling_timeout:.0f} s; stopping it")
    vastai(cfg, "stop", "instance", str(instance), raw=False)
    if args.no_fallback:
        raise BoxError(f"instance {instance} could not get its GPUs back; stopped it again")
    new, info = create_fallback(cfg, instance)
    return {**summary(new, info), "created": True, "replaced": instance}


def cmd_down(cfg: Config, args) -> dict:
    if args.all:
        rows = vastai(cfg, "show", "instances")
        rows = rows if isinstance(rows, list) else []
        targets = [int(r["id"]) for r in rows if r.get("label") == cfg.label and classify(r) != "stopped"]
        saved = cfg.instance_id()
        if saved is not None and saved not in targets:
            info = show(cfg, saved)
            if classify(info) not in ("stopped", "missing"):
                targets.append(saved)
    else:
        saved = cfg.instance_id()
        if saved is None:
            raise ConfigError("no instance id: set SMOKEBOX_INSTANCE_ID")
        targets = [saved]
    stopped = []
    for instance in targets:
        info = show(cfg, instance)
        if classify(info) in ("stopped", "missing"):
            log(f"instance {instance} is already {classify(info)}")
            continue
        log(f"stopping instance {instance}")
        vastai(cfg, "stop", "instance", str(instance), raw=False)
        stopped.append(instance)
    if args.wait:
        deadline = time.monotonic() + cfg.down_timeout
        for instance in stopped:
            while classify(show(cfg, instance)) not in ("stopped", "missing"):
                if time.monotonic() >= deadline:
                    raise BoxError(f"instance {instance} still not stopped after {cfg.down_timeout:.0f} s")
                time.sleep(cfg.poll)
    return {"stopped": stopped, "checked": targets}


def cmd_status(cfg: Config, args) -> dict:
    instance = cfg.instance_id()
    if instance is None:
        raise ConfigError("no instance id: set SMOKEBOX_INSTANCE_ID or run `box.py up`")
    return summary(instance, show(cfg, instance))


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)
    up = sub.add_parser("up", help="start the box, renting a new one if it stays in SCHEDULING")
    up.add_argument("--no-fallback", action="store_true", help="never rent a replacement")
    down = sub.add_parser("down", help="stop the box (never destroys it)")
    down.add_argument("--wait", action="store_true", help="wait until Vast reports it stopped")
    down.add_argument("--all", action="store_true", help="stop every instance with the smokebox label")
    sub.add_parser("status", help="show the box's state")
    for parser in (up, down, sub.choices["status"]):
        parser.add_argument("--json", action="store_true", help="print the result as JSON")
    args = p.parse_args(argv)
    cfg = Config()
    try:
        result = {"up": cmd_up, "down": cmd_down, "status": cmd_status}[args.command](cfg, args)
    except BoxError as e:
        if args.json:
            print(json.dumps({"error": str(e)}))
        log(f"error: {e}")
        return e.code
    if args.json:
        print(json.dumps(result))
    elif args.command == "down":
        print("stopped: " + (" ".join(map(str, result["stopped"])) or "nothing running"))
    else:
        print(" ".join(f"{k}={v}" for k, v in result.items() if v is not None))
    return 0


if __name__ == "__main__":
    sys.exit(main())
