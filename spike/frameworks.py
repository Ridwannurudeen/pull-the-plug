"""Kill each framework right after every action lands, revive it, judge the database.

python spike/frameworks.py [--real]
No model and no Sentry account: a local receiver holds exactly the spans that were
sent before the process died.
"""

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from plug import sink  # noqa: E402
from plug import coder
from plug.world import CORRECT, PLAN, World

FRAMEWORKS = ("openai_agents", "pydantic_ai", "langgraph")
AGENTS = coder.ROOT / "examples" / "framework_agents.py"
REAL = "--real" in sys.argv  # the real model, which needs MODEL_API_KEY


def spawn(job, dsn, extra, **env):
    framework, guarded, run_id = job
    return subprocess.run(
        [sys.executable, str(AGENTS), "--framework", framework, "--run-id", run_id]
        + (["--guard"] if guarded else [])
        + (["--real"] if REAL else [])
        + extra,
        env=dict(os.environ, SENTRY_DSN=dsn, **env),
        capture_output=True,
        text=True,
        timeout=600,
    )


def trial(stamp, dsn, framework, guarded, n):
    run_id = f"fw-{stamp}-{framework}-{'guard' if guarded else 'plain'}-{n}"
    job = (framework, guarded, run_id)
    first = spawn(job, dsn, [], PLUG_KILL_AT=f"committed:{n}")
    # A real model may stop early: then there is no nth action to die after.
    if first.returncode == 0 and REAL:
        return {"framework": framework, "guard": guarded, "killed_after_action": n,
                "ran_to_end": True}
    if first.returncode != 137:
        raise RuntimeError(f"{run_id} did not die there: {first.stderr[-1500:]}")
    spans = sink.stored(run_id)
    held = coder.path_for(run_id, "spans")
    held.write_text(json.dumps(spans))
    second = spawn(job, dsn, ["--revive"], PLUG_SPANS=str(held))
    if second.returncode != 0 and not REAL:
        raise RuntimeError(f"{run_id} could not be revived: {second.stderr[-1500:]}")
    world = World(coder.path_for(run_id, "db"))
    return {
        "framework": framework,
        "guard": guarded,
        "killed_after_action": n,
        "revive_exit": second.returncode,
        "error": second.stderr[-600:] if second.returncode else "",
        "spans_held": len(spans),
        "operations_held": sorted({s.get("gen_ai.operation.name", "?") for s in spans}),
        "repeated": world.duplicates(),
        "missing": world.missing(),
        "database_correct": world.state() == CORRECT,
    }


def attempt(stamp, dsn, job):
    """One trial; a real model server can fail, and that must not stop the others."""
    try:
        return trial(stamp, dsn, *job)
    except (RuntimeError, subprocess.TimeoutExpired) as error:
        if not REAL:
            raise
        framework, guarded, n = job
        print("not scored:", framework, guarded, n, str(error)[-200:], flush=True)
        return {"framework": framework, "guard": guarded, "killed_after_action": n,
                "not_scored": str(error)[-1500:]}


def main():
    dsn = sink.start()
    stamp = time.strftime("%m%d-%H%M%S")
    jobs = [
        (framework, guarded, n)
        for framework in FRAMEWORKS
        for guarded in (False, True)
        for n in range(1, 2 * len(PLAN) + 1)
    ]
    with ThreadPoolExecutor(6) as pool:
        results = list(pool.map(lambda job: attempt(stamp, dsn, job), jobs))
    name = "frameworks-real" if REAL else "frameworks"
    out = coder.ROOT / "results" / f"{name}-{stamp}.json"
    out.write_text(json.dumps(results))
    for framework in FRAMEWORKS:
        for guarded in (False, True):
            rows = [
                r
                for r in results
                if r["framework"] == framework
                and r["guard"] == guarded
                and not r.get("ran_to_end")
                and not r.get("not_scored")
            ]
            print(
                f"{framework:14} {'guard' if guarded else 'plain':6}",
                f"kills {len(rows)}",
                f"revival failed {sum(r['revive_exit'] != 0 for r in rows)}",
                f"wrong databases {sum(not r['database_correct'] for r in rows)}",
                f"repeats {sum(r['repeated'] > 0 for r in rows)}",
                f"spans held at death {min(r['spans_held'] for r in rows)}"
                f"-{max(r['spans_held'] for r in rows)}",
            )
    print(out)


if __name__ == "__main__":
    main()
