"""Kill every arm at every named point, revive it, and judge the database.

python spike/sweep.py
No model and no Sentry account: a scripted model, and a local receiver that holds
exactly the spans the SDK sent before the process died.
"""

import collections
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from plug import sink  # noqa: E402

from plug import coder, revive
from plug.scripted import scripted
from plug.world import CORRECT, PLAN, World

PARALLEL = 8
ACTIONS = 2 * len(PLAN)  # side effects in a full run
TURNS = 3 * len(PLAN) + 2  # model turns in a full run


def child(step, run_id, arm_name):
    """One life of the agent: its first, or the one that revives it."""
    coder.start(type("Args", (), {"run_id": run_id}))
    arm = coder.ARMS[arm_name]
    world = World(
        coder.path_for(run_id, "db"),
        reply_delay=(0, 0),
        committed=lambda: coder.mark("committed"),
    )
    journal = coder.path_for(run_id, "journal")
    if step == "run":
        print(coder.run(run_id, world, arm, scripted, journal))
    else:
        spans = []
        if not arm.journal:
            with open(coder.path_for(run_id, "spans")) as held:
                spans = json.load(held)
        print(revive.resume(run_id, spans, world, arm, scripted, journal))


def spawn(step, run_id, arm, dsn, kill_at=""):
    env = dict(os.environ, SENTRY_DSN=dsn, PLUG_KILL_AT=kill_at)
    return subprocess.run(
        [sys.executable, __file__, step, run_id, arm],
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
    )


def trial(job):
    stamp, arm, point, n, dsn = job
    run_id = f"sweep-{stamp}-{arm}-{point}-{n}"
    first = spawn("run", run_id, arm, dsn, f"{point}:{n}")
    # A key made from the request skips the repeated step, so it has two fewer commits.
    if first.returncode == 0 and arm == "request-key" and point == "committed":
        return None
    if first.returncode != 137:
        raise RuntimeError(f"{run_id} did not die there: {first.stderr[-800:]}")
    spans = sink.stored(run_id)
    coder.path_for(run_id, "spans").write_text(json.dumps(spans))
    second = spawn("revive", run_id, arm, dsn)
    if second.returncode != 0:
        raise RuntimeError(f"{run_id} could not be revived: {second.stderr[-800:]}")
    world = World(coder.path_for(run_id, "db"))
    return {
        "arm": arm,
        "point": point,
        "n": n,
        "spans_held": len(spans),
        "paused": second.stdout.strip().startswith("paused"),
        "repeated": world.duplicates(),
        "missing": world.missing(),
        "database_correct": world.state() == CORRECT,
    }


def main():
    dsn = sink.start()
    stamp = time.strftime("%m%d-%H%M%S")
    jobs = []
    for name, arm in coder.ARMS.items():
        points = {"chat": TURNS, "committed": ACTIONS, "result": ACTIONS}
        if arm.intent:
            points.update(intent=ACTIONS, intent_sent=ACTIONS)
        jobs += [
            (stamp, name, point, n, dsn)
            for point, count in points.items()
            for n in range(1, count + 1)
        ]
    with ThreadPoolExecutor(PARALLEL) as pool:
        results = [r for r in pool.map(trial, jobs) if r]
    seconds = float(os.environ.get("SCRIPTED_SECONDS", 0.05))
    out = coder.ROOT / "results" / f"sweep-{stamp}.json"
    out.write_text(json.dumps({"model_seconds": seconds, "trials": results}))
    for name in coder.ARMS:
        rows = [r for r in results if r["arm"] == name]
        total = collections.Counter()
        for r in rows:
            total["kills"] += 1
            total["paused for a person"] += r["paused"]
            total["runs with a repeat"] += r["repeated"] > 0
            total["runs with a step lost"] += r["missing"] > 0 and not r["paused"]
            total["database wrong"] += not r["database_correct"] and not r["paused"]
        print(f"{name:12}", dict(total))
    print(out)


if __name__ == "__main__":
    if len(sys.argv) > 1:
        child(*sys.argv[1:])
    else:
        main()
