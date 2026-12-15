#!/usr/bin/env python3
"""A stand-in for the vastai CLI, driven by a JSON scenario file.

FAKE_VASTAI_SCENARIO names the scenario, which this script also updates:

    {"instances": {"100": {"label": "vodka-smokebox",
                           "states": [{"actual_status": "exited", ...}, ...]}},
     "offers": [{"id": 9, ...}],
     "create": {"success": true, "new_contract": 200},
     "new_states": [{"actual_status": "loading"}, {"actual_status": "running"}],
     "after_stop": {"actual_status": "exited", "intended_status": "stopped"}}

Each `show instance` returns the instance's next state (the last one
repeats). `start` and `stop` print text like the real CLI, which prints no
JSON for them even with --raw. Every call is appended to FAKE_VASTAI_LOG.
"""

import json
import os
import sys


def main() -> int:
    path = os.environ["FAKE_VASTAI_SCENARIO"]
    with open(path) as f:
        sc = json.load(f)
    argv = sys.argv[1:]
    with open(os.environ["FAKE_VASTAI_LOG"], "a") as f:
        f.write(json.dumps(argv) + "\n")
    args = [a for a in argv if a != "--raw"]
    instances = sc.setdefault("instances", {})

    def current(iid):
        inst = instances[iid]
        state = dict(inst["states"][0])
        state.setdefault("id", int(iid))
        state.setdefault("label", inst.get("label"))
        return state

    out = None
    if args[:2] == ["show", "instance"]:
        iid = args[2]
        if iid not in instances:
            out = {"instances": None}
        else:
            out = current(iid)
            if len(instances[iid]["states"]) > 1:
                instances[iid]["states"].pop(0)
    elif args[:2] == ["show", "instances"]:
        out = [current(iid) for iid in instances]
    elif args[:2] == ["start", "instance"]:
        print(f"starting instance {args[2]}.")
    elif args[:2] == ["stop", "instance"]:
        iid = args[2]
        if iid in instances:
            instances[iid]["states"] = [sc.get("after_stop", {"actual_status": "exited", "intended_status": "stopped"})]
        print(f"stopping instance {iid}.")
    elif args[:2] == ["search", "offers"]:
        out = sc.get("offers", [])
    elif args[:2] == ["create", "instance"]:
        out = sc.get("create", {"success": False})
        if out.get("success"):
            label = args[args.index("--label") + 1] if "--label" in args else None
            instances[str(out["new_contract"])] = {"label": label, "states": sc.get("new_states", [{"actual_status": "running"}])}
    elif args[:2] == ["destroy", "instance"]:
        print("the controller must never destroy", file=sys.stderr)
        return 3
    else:
        print(f"fake vastai: unknown command {args}", file=sys.stderr)
        return 2
    with open(path, "w") as f:
        json.dump(sc, f)
    if out is not None:
        print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
