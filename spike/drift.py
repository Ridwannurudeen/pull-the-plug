"""Kill each framework after every action and revive it with a model that acts differently.

python spike/drift.py
What the model does differently, and the keys compared, are in spike/drift_agent.py. The
revived run starts the task again from the beginning, as on a new machine: the local files
are gone, and only the shop is left, and for the guard the stand-in for Sentry. One drift
is also run with the framework's state file kept. A revival that stops is revived once
more, by a model that makes no slip. No model and no Sentry account.
"""

import collections
import contextlib
import gc
import hashlib
import json
import os
import platform
import re
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from drift_agent import HAPPENED, MADE_UP  # noqa: E402
from recovery import versions  # noqa: E402

from plug import coder, sink  # noqa: E402
from plug.world import CORRECT, PLAN, PLANNED, World  # noqa: E402

AGENT = coder.ROOT / "spike" / "drift_agent.py"
GUARD = coder.ROOT / "plug" / "guard.py"
FRAMEWORKS = ("openai_agents", "pydantic_ai", "langgraph")
KEYS = ("step", "count", "plan", "guard")
KILLS = range(1, 2 * len(PLAN) + 1)


def cells():
    """(framework, drift, key, state file). What never happened runs in LangGraph only."""
    for framework in FRAMEWORKS:
        for drift in HAPPENED:
            for key in KEYS:
                yield framework, drift, key, "lost"
        for drift in ("wrong-file", "wrong-file-dead"):
            yield framework, drift, "guard-checked", "lost"
        yield framework, "words", "call", "lost"
        for key in ("call", "step"):
            yield framework, "read-skipped", key, "kept"
    for drift in ("exact", *MADE_UP):
        for key in KEYS:
            yield "langgraph", drift, key, "lost"
    for drift in HAPPENED:
        yield "langgraph", drift, "step-strict", "lost"
    for key in ("count-all", "guard-all"):
        yield "langgraph", "words", key, "lost"


def spawn(dsn, run_id, framework, drift, key, life, *extra, **env):
    command = [sys.executable, str(AGENT), "--framework", framework, "--drift", drift]
    command += ["--key", key, "--run-id", run_id, "--life", life, *extra]
    return subprocess.run(
        command,
        env=dict(os.environ, SENTRY_DSN=dsn, **env),
        capture_output=True,
        text=True,
        timeout=600,
    )


def judged(world, life):
    """How a life ended, and what the shop holds now.

    right    it finished, and the database is as the plan leaves it
    stopped  it refused to go on, and no script has run too often
    wrong    a script has run too often, or it finished with a wrong database
    """
    done = collections.Counter((kind, path) for kind, path, *_ in world.effects())
    twice, never = done - PLANNED, PLANNED - done

    def total(actions, kind):
        return sum(n for (k, _), n in actions.items() if k == kind)

    stop = re.search(
        r"^\S*\b((?:Diverged|Ambiguous|Refused): .*)", life.stderr, re.MULTILINE
    )
    if life.returncode and not stop:
        raise RuntimeError(f"a revived run failed: {life.stderr[-600:]}")
    if total(twice, "script"):
        outcome = "wrong"
    elif life.returncode:
        outcome = "stopped"
    else:
        outcome = "right" if world.state() == CORRECT else "wrong"
    return {
        "outcome": outcome,
        "stopped_by": stop[1] if life.returncode else "",
        "scripts_repeated": total(twice, "script"),
        "scripts_missing": total(never, "script"),
        "entries_repeated": total(twice, "changelog"),
        "entries_missing": total(never, "changelog"),
        "database": world.state(),
    }


def clean(runs):
    gc.collect()  # closes the connections made here, which Windows waits for
    for path in (coder.ROOT / "runs").glob(f"{runs}*"):
        with contextlib.suppress(PermissionError):
            path.unlink()


def attempt(run_id, dsn, framework, drift, key, state, n):
    job = (dsn, run_id, framework, drift, key)
    first = spawn(*job, "dead", PLUG_KILL_AT=f"committed:{n}")
    if first.returncode != 137:
        raise RuntimeError(f"it did not die there: {first.stderr[-600:]}")
    world = World(coder.path_for(run_id, "db"))

    def revive(life):
        extra = ["--landed", str(n)] if state == "kept" else []
        if state == "lost":
            for path in (coder.ROOT / "runs").glob(f"{run_id}.state*"):
                path.unlink()
        if key.startswith("guard"):
            held = coder.path_for(run_id, "spans")
            held.write_text(json.dumps(sink.stored(run_id)))
            extra = ["--spans", str(held)]
        return judged(world, spawn(*job, life, *extra))

    row = {
        "framework": framework,
        "drift": drift,
        "key": key,
        "state": state,
        "killed_after_action": n,
        **revive("revived"),
    }
    if row["outcome"] == "stopped":
        row["revived_again"] = revive("again")
    return row


def trial(stamp, dsn, *cell):
    """One kill and what came of it. If a process fails for a reason of its own, begin anew.

    A busy Windows machine now and then refuses a process its first socket. The attempts
    given up on are kept in the row."""
    failed = []
    while True:
        run_id = "-".join(["drift", stamp, *map(str, cell), f"try{len(failed) + 1}"])
        try:
            return {**attempt(run_id, dsn, *cell), "failed_attempts": failed}
        except (
            RuntimeError,
            OSError,
            sqlite3.Error,
            subprocess.TimeoutExpired,
        ) as error:
            failed.append(str(error))
            if len(failed) == 3:
                raise
        finally:
            clean(f"{run_id}.")


def main():
    dsn = sink.start()
    stamp = time.strftime("%m%d-%H%M%S")
    jobs = [(*cell, n) for cell in cells() for n in KILLS]
    with ThreadPoolExecutor(12) as pool:
        results = list(pool.map(lambda job: trial(stamp, dsn, *job), jobs))
    about = {
        "platform": platform.platform(),
        "python": platform.python_version(),
        "packages": versions(),
        "plug/guard.py": hashlib.sha256(GUARD.read_bytes()).hexdigest(),
    }
    clean(f"drift-{stamp}-")
    out = coder.ROOT / "results" / f"drift-{stamp}.json"
    out.write_text(json.dumps({**about, "trials": results}))
    for cell in cells():
        rows = [
            r
            for r in results
            if (r["framework"], r["drift"], r["key"], r["state"]) == cell
        ]
        ends = collections.Counter(r["outcome"] for r in rows)
        again = [r["revived_again"]["outcome"] for r in rows if "revived_again" in r]
        finished = [r for r in rows if not r["stopped_by"]]
        framework, drift, key, state = cell
        print(
            f"{framework:14} {drift:18} key {key:13} state {state}",
            f"kills {len(rows)}",
            f"wrong databases {ends['wrong']}",
            f"stopped {ends['stopped']}, of which for good {again.count('stopped')}",
            f"entries repeated {sum(r['entries_repeated'] for r in finished)}",
            f"entries lost {sum(r['entries_missing'] for r in finished)}",
        )
    print("attempts given up on:", sum(len(r["failed_attempts"]) for r in results))
    print(out)


if __name__ == "__main__":
    main()
