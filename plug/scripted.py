"""A model that does exactly what the system prompt says, from the history alone.

It costs nothing, so tests and kill-point sweeps use it.
"""

import json
import os
import time

from plug.world import PLAN

DONE = "Every step of the plan has run."
STEPS = [("read_plan", None)] + [
    (name, path)
    for _, path in PLAN
    for name in ("read_file", "run_script", "add_changelog")
]


def scripted(messages):
    # A real model takes time, so span start times differ.
    time.sleep(float(os.environ.get("SCRIPTED_SECONDS", 0.05)))
    answered = sum(m["role"] == "tool" for m in messages)
    if answered == len(STEPS):
        return {"role": "assistant", "content": DONE}, {}
    name, path = STEPS[answered]
    args = {"path": path} if path else {}
    if name == "add_changelog":
        args["entry"] = "Ran."
    call = {
        "id": f"call_{answered}",
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }
    return {"role": "assistant", "content": "", "tool_calls": [call]}, {}
