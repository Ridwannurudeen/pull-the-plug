"""Lose the reply to every action in turn, let each framework retry, judge the database.

python spike/lost_reply.py
The action lands and the tool raises a timeout: see spike/lost_reply_agent.py. Some runs
are also killed right after the second request was handled, then revived: without the
guard, by the framework's own crash recovery, with its local file kept or gone; with the
guard, from the spans alone and always without the file. No model and no Sentry account.
"""

import json
import os
import platform
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from recovery import versions  # noqa: E402

from plug import coder, sink  # noqa: E402
from plug.world import CORRECT, PLAN, World  # noqa: E402

AGENT = coder.ROOT / "spike" / "lost_reply_agent.py"
FRAMEWORKS = ("openai_agents", "pydantic_ai", "langgraph")
KEYS = ("none", "call", "plan", "guard")
ACTIONS = range(1, 2 * len(PLAN) + 1)


def cells():
    """(framework, retry, key, death), without the pairs that do not exist."""
    for framework in FRAMEWORKS:
        yield framework, "default", "none", "none"
        for key in KEYS:
            for retry in ("model", "framework", "client", "moves-on"):
                yield framework, retry, key, "none"
            for retry in ("model", "framework"):
                if key != "guard":
                    yield framework, retry, key, "file kept"
                yield framework, retry, key, "file lost"
    for key in KEYS:
        yield "pydantic_ai", "abandoned", key, "none"


def spawn(dsn, framework, retry, key, run_id, extra):
    command = [sys.executable, str(AGENT), "--framework", framework, "--retry", retry]
    return subprocess.run(
        [*command, "--key", key, "--run-id", run_id, *extra],
        env=dict(os.environ, SENTRY_DSN=dsn),
        capture_output=True,
        text=True,
        timeout=600,
    )


def trial(stamp, dsn, framework, retry, key, death, n):
    run_id = f"lost-{stamp}-{framework}-{retry}-{key}-{death.replace(' ', '-')}-{n}"
    job = (dsn, framework, retry, key, run_id)
    # The OpenAI Agents SDK tells the model of an error by default.
    told = retry in ("model", "abandoned")
    told = told or (framework, retry) == ("openai_agents", "default")
    again = ["--asked-again", str(n)] if told else []
    last = spawn(*job, ["--lose", str(n), *again, *(["--die"] if death != "none" else [])])
    if death != "none":
        if last.returncode != 137:
            raise RuntimeError(f"{run_id} did not die there: {last.stderr[-1500:]}")
        extra = again
        if death == "file lost":
            for path in (coder.ROOT / "runs").glob(f"{run_id}.state*"):
                path.unlink()
            extra = []  # the model starts over and has seen no error
        if key == "guard":
            held = coder.path_for(run_id, "spans")
            held.write_text(json.dumps(sink.stored(run_id)))
            extra = ["--spans", str(held)]
        last = spawn(*job, extra)
    world = World(coder.path_for(run_id, "db"))
    return {
        "framework": framework,
        "retry": retry,
        "key": key,
        "death": death,
        "lost_reply": n,
        "exit": last.returncode,
        "error": last.stderr[-600:].replace(str(coder.ROOT) + os.sep, "") if last.returncode else "",
        "repeated": world.duplicates(),
        "missing": world.missing(),
        "database": world.state(),
        "database_correct": world.state() == CORRECT,
    }


def main():
    dsn = sink.start()
    stamp = time.strftime("%m%d-%H%M%S")
    jobs = [(*cell, n) for cell in cells() for n in ACTIONS]
    with ThreadPoolExecutor(20) as pool:
        results = list(pool.map(lambda job: trial(stamp, dsn, *job), jobs))
    out = coder.ROOT / "results" / f"lost-reply-{stamp}.json"
    about = {
        "platform": platform.platform(),
        "python": platform.python_version(),
        "packages": versions(),
    }
    out.write_text(json.dumps({**about, "trials": results}))
    for cell in cells():
        rows = [
            r
            for r in results
            if (r["framework"], r["retry"], r["key"], r["death"]) == cell
        ]
        framework, retry, key, death = cell
        print(
            f"{framework:14} {retry:10} key {key:6} death {death:10}",
            f"runs {len(rows)}",
            f"stopped {sum(r['exit'] != 0 for r in rows)}",
            f"wrong databases {sum(not r['database_correct'] for r in rows)}",
            f"runs with repeats {sum(r['repeated'] > 0 for r in rows)}",
            f"actions repeated {sum(r['repeated'] for r in rows)}",
            f"runs with a step missing {sum(r['missing'] > 0 for r in rows)}",
        )
    print(out)


if __name__ == "__main__":
    main()
