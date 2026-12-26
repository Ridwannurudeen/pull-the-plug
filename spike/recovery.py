"""Kill each framework right after every action lands and let its own recovery resume it.

python spike/recovery.py
The same kills as spike/frameworks.py, against the frameworks' documented crash recovery
instead of a restart: see examples/framework_recovery.py. Each is also revived as on a new
machine, with every local file of the run gone and only the shop (and for the guard, the
stand-in for Sentry) left. No model and no Sentry account.
"""

import importlib.metadata
import json
import os
import platform
import sys
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from frameworks import FRAMEWORKS, spawn  # noqa: E402

from plug import coder, sink  # noqa: E402
from plug.world import CORRECT, PLAN, World  # noqa: E402

VARIANTS = ("none", "call", "step", "guard")  # the framework's key, or our guard instead
PACKAGES = (
    "langgraph",
    "langgraph-checkpoint-sqlite",
    "langchain-core",
    "pydantic-ai-slim",
    "openai-agents",
    "dbos",
    "dbos-openai-agents",
    "sentry-sdk",
)


def versions():
    folders = [str(coder.ROOT / ".deps-frameworks"), str(coder.ROOT / ".deps"), *sys.path]
    return {
        name: next(iter(importlib.metadata.distributions(name=name, path=folders))).version
        for name in PACKAGES
    }


def trial(stamp, dsn, framework, variant, disk, n):
    run_id = f"rec-{stamp}-{framework}-{variant}-{disk}-{n}"
    job = (framework, variant == "guard", run_id)
    extra = [] if variant == "guard" else ["--recovery", variant]
    first = spawn(job, dsn, extra, PLUG_KILL_AT=f"committed:{n}")
    if first.returncode != 137:
        raise RuntimeError(f"{run_id} did not die there: {first.stderr[-1500:]}")
    world = World(coder.path_for(run_id, "db"))
    done_at_death = len(world.effects())
    if disk == "lost":
        for path in (coder.ROOT / "runs").glob(f"{run_id}.*"):
            if path.suffix != ".db":
                path.unlink()
    held = coder.path_for(run_id, "spans")
    held.write_text(json.dumps(sink.stored(run_id)))
    second = spawn(job, dsn, [*extra, "--revive"], PLUG_SPANS=str(held))
    return {
        "framework": framework,
        "variant": variant,
        "disk": disk,
        "killed_after_action": n,
        "done_at_death": done_at_death,
        "revive_exit": second.returncode,
        "error": second.stderr[-600:] if second.returncode else "",
        "repeated": world.duplicates(),
        "missing": world.missing(),
        "database": world.state(),
        "database_correct": world.state() == CORRECT,
    }


def main():
    dsn = sink.start()
    stamp = time.strftime("%m%d-%H%M%S")
    jobs = [
        (framework, variant, disk, n)
        for framework in FRAMEWORKS
        for variant in VARIANTS
        for disk in ("kept", "lost")
        for n in range(1, 2 * len(PLAN) + 1)
    ]
    with ThreadPoolExecutor(6) as pool:
        results = list(pool.map(lambda job: trial(stamp, dsn, *job), jobs))
    out = coder.ROOT / "results" / f"recovery-{stamp}.json"
    about = {
        "platform": platform.platform(),
        "python": platform.python_version(),
        "packages": versions(),
    }
    out.write_text(json.dumps({**about, "trials": results}))
    for framework in FRAMEWORKS:
        for variant in VARIANTS:
            for disk in ("kept", "lost"):
                rows = [
                    r
                    for r in results
                    if (r["framework"], r["variant"], r["disk"])
                    == (framework, variant, disk)
                ]
                print(
                    f"{framework:14} {variant:6} disk {disk}",
                    f"kills {len(rows)}",
                    f"revival failed {sum(r['revive_exit'] != 0 for r in rows)}",
                    f"wrong databases {sum(not r['database_correct'] for r in rows)}",
                    f"runs with repeats {sum(r['repeated'] > 0 for r in rows)}",
                    f"actions repeated {sum(r['repeated'] for r in rows)}",
                    f"lost steps {sum(r['missing'] for r in rows)}",
                )
    print(out)


if __name__ == "__main__":
    main()
