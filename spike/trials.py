"""Scored trials with the real model: kill at a random moment, revive, judge the database.

python spike/trials.py 20 stock full
python spike/trials.py 20 stock stop-handler intent-only --deploy
python spike/trials.py --times results/trials-1224-200.json named
--times takes the kill times of a published result or plan file, so a later arm
is killed at the same moments as the ones already run.
--deploy stops the agent as a deploy does: SIGTERM, then SIGKILL ten seconds later.
Needs SENTRY_DSN, SENTRY_AUTH_TOKEN, SENTRY_ORG and MODEL_API_KEY.
"""

import hashlib
import json
import platform
import random
import subprocess
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import sentry_sdk

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from plug.coder import ROOT, model_name, path_for, world_for
from plug.world import CORRECT

PARALLEL = 8
GRACE = 10  # seconds between SIGTERM and SIGKILL, as docker stop allows


def command(module, run_id, arm):
    return [sys.executable, "-m", module, "--run-id", run_id, "--arm", arm]


def events(run_id):
    path = path_for(run_id, "events")
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def tokens(recorded):
    return sum(e["tokens"] for e in recorded if e["point"] == "chat")


def environment():
    """What ran, so a result file can be traced back to it."""
    sources = sorted((ROOT / "plug").glob("*.py"))
    return {
        "platform": platform.platform(),
        "python": platform.python_version(),
        "sentry_sdk": sentry_sdk.VERSION,
        "model": model_name(),
        "plug_sha256": hashlib.sha256(
            b"".join(p.read_bytes().replace(b"\r\n", b"\n") for p in sources)
        ).hexdigest(),
    }


def stop(agent, deploy):
    if deploy:
        agent.terminate()
        try:
            agent.wait(timeout=GRACE)
        except subprocess.TimeoutExpired:
            agent.kill()
    else:
        agent.kill()
    agent.wait()


def trial(run_id, arm, kill_after, deploy):
    with open(path_for(run_id, "log"), "w") as out:
        agent = subprocess.Popen(
            command("plug.coder", run_id, arm), cwd=ROOT, stdout=out, stderr=out
        )
        try:
            agent.wait(timeout=kill_after)
            killed = False
        except subprocess.TimeoutExpired:
            stop(agent, deploy)
            killed = True
        before = events(run_id)
        at_kill = len(world_for(run_id).effects())
        revived = seconds = None
        if killed:
            started = time.time()
            revived = subprocess.run(
                command("plug.revive", run_id, arm),
                cwd=ROOT,
                stdout=out,
                stderr=out,
                timeout=1800,
            ).returncode
            seconds = round(time.time() - started)
    after = events(run_id)[len(before) :]
    history = next((e for e in after if e["point"] == "history"), None)
    world = world_for(run_id)
    result = {
        "run": run_id,
        "arm": arm,
        "killed_after": round(kill_after, 1) if killed else None,
        "last_point_before_kill": before[-1]["point"] if before else "start",
        "actions_at_kill": at_kill,
        "revive_exit": revived,
        "revive_seconds": seconds,
        "spans_held": history["spans"] if history else None,
        "tokens_before": tokens(before),
        "tokens_after": tokens(after),
        "allowance": sum(
            e["allowance"] for e in before + after if e["point"] == "chat"
        ),
        "agent_failed": not killed and agent.returncode != 0,
        "flush_seconds": [
            e["seconds"] for e in before + after if e["point"] == "flushed"
        ],
        "repeated": world.duplicates(),
        "missing": world.missing(),
        "database_correct": world.state() == CORRECT,
        "paused": path_for(run_id, "log").read_text(errors="replace").find("\npaused:")
        >= 0,
    }
    print(json.dumps(result), flush=True)
    return result


def published_times(path):
    held = json.loads(Path(path).read_text())
    return [t for part in held.get("batches", [held]) for t in part["kill_after_seconds"]]


def main():
    deploy = "--deploy" in sys.argv
    if deploy and os.name == "nt":
        raise SystemExit("--deploy needs SIGTERM: run it on Linux or macOS")
    words = [a for a in sys.argv[1:] if a != "--deploy"]
    times_from = None
    if words[0] == "--times":
        times_from, arms = words[1], words[2:]
        times = published_times(times_from)
        each = len(times)
    else:
        each, arms = int(words[0]), words[1:]
    stamp = time.strftime("%m%d-%H%M%S")
    rng = random.Random(stamp)
    # Every arm gets the same kill times, so they are compared like for like.
    if not times_from:
        times = [rng.uniform(5, 90) for _ in range(each)]
    jobs = [
        (f"{arm}-{stamp}-{i}", arm, times[i], deploy)
        for i in range(each)
        for arm in arms
    ]
    planned = {
        **environment(),
        "stop": f"SIGTERM, SIGKILL after {GRACE} s" if deploy else "SIGKILL",
        "arms": arms,
        "kill_after_seconds": times,
        **({"kill_times_from": times_from} if times_from else {}),
    }
    # Written before any run starts: the kill times cannot be picked afterwards.
    (ROOT / "results" / f"trials-{stamp}-plan.json").write_text(json.dumps(planned))
    with ThreadPoolExecutor(PARALLEL) as pool:
        results = list(pool.map(lambda job: trial(*job), jobs))
    (ROOT / "results" / f"trials-{stamp}.json").write_text(
        json.dumps({**planned, "trials": results})
    )
    print("allowance used", round(sum(r["allowance"] for r in results), 4))
    print("runs where the agent failed on its own", sum(r["agent_failed"] for r in results))
    for arm in arms:
        # Every killed run counts, including any that never came back.
        rows = [r for r in results if r["arm"] == arm and r["killed_after"]]
        print(
            arm,
            {
                "killed": len(rows),
                "revival_failed": sum(r["revive_exit"] != 0 for r in rows),
                "database_wrong": sum(not r["database_correct"] for r in rows),
                "paused_for_a_person": sum(r["paused"] for r in rows),
                "runs_with_a_repeat": sum(r["repeated"] > 0 for r in rows),
                "runs_with_a_step_lost": sum(r["missing"] > 0 for r in rows),
            },
        )


if __name__ == "__main__":
    main()
