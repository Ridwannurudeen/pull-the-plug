"""Stop agent containers in the middle of their job, start fresh ones, judge the shop.

python spike/containers.py        needs Docker; takes about ten minutes
No model and no Sentry account: see compose.yml. A container has a read-only disk and the
next one gets the same command, so all it can know comes from the shop and from Sentry.
"""

import collections
import json
import os
import random
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from plug.world import CORRECT, PLANNED  # noqa: E402

CAUSES = ("deploy", "kill", "kill twice", "none")
EACH = 5


def docker(*args):
    done = subprocess.run(
        ["docker", *args], cwd=ROOT, capture_output=True, text=True, timeout=900
    )
    if done.returncode:
        raise RuntimeError(f"docker {' '.join(args)}: {done.stderr[-800:]}")
    return done.stdout.strip()


def ask(address):
    with urllib.request.urlopen(f"http://127.0.0.1:{address}", timeout=30) as response:
        return json.load(response)


def actions(run_id):
    return ask(f"8770/run/{run_id}.json")["rows"]


def container(name, run_id):
    docker(
        *("compose", "run", "-d", "--no-deps", "--name", name),
        *("agent", "--run-id", run_id),
    )


def end(name, cause):
    """Stop a container and return its exit code: 0 or 137 if it was still working."""
    docker("stop" if cause == "deploy" else "kill", name)
    return int(docker("inspect", "-f", "{{.State.ExitCode}}", name))


def trial(job):
    stamp, cause, n = job
    run_id = f"box-{stamp}-{cause.replace(' ', '-')}-{n}"
    codes = []
    # Seconds from an attempt's first own action until it is stopped.
    waits = {"none": [], "kill twice": [(0, 6), (0, 6)]}.get(cause, [(0, 15)])
    for life, (low, high) in enumerate(waits):
        held = len(actions(run_id))
        container(f"{run_id}-{life}", run_id)
        while len(actions(run_id)) == held:
            time.sleep(0.2)
        time.sleep(random.uniform(low, high))
        codes.append(end(f"{run_id}-{life}", cause))
    last = f"{run_id}-{len(waits)}"
    container(last, run_id)
    code = int(docker("wait", last))
    held = ask(f"8770/run/{run_id}.json")
    done = collections.Counter((row["kind"], row["name"]) for row in held["rows"])
    names = [f"{run_id}-{life}" for life in range(len(waits) + 1)]
    log = docker("logs", last)[-600:]
    docker("rm", *names)
    return {
        "run": run_id,
        "cause": cause,
        "exit_codes": [*codes, code],
        "repeated": sum((done - PLANNED).values()),
        "missing": sum((PLANNED - done).values()),
        "database_correct": held["database"] == CORRECT,
        "log": log,
    }


def abandoned(stamp):
    """A death nothing takes over: seconds until the issue is there."""
    before = len(ask("9000/issues")["crons"])
    run_id = f"box-{stamp}-abandoned"
    container(run_id, run_id)
    time.sleep(10)
    end(run_id, "kill")
    died = time.time()
    docker("rm", run_id)
    while time.time() - died < 600:
        issues = ask("9000/issues")["crons"]
        if len(issues) > before:
            return {"seconds": round(time.time() - died), "issue": issues[-1]}
        time.sleep(1)
    raise RuntimeError("no issue within ten minutes")


def main():
    stamp = time.strftime("%m%d-%H%M%S")
    docker("compose", "--profile", "agent", "build")
    docker("compose", "up", "-d", "shop", "sentry")
    try:
        time.sleep(3)
        jobs = [(stamp, cause, n) for cause in CAUSES for n in range(EACH)]
        with ThreadPoolExecutor(5) as pool:
            results = list(pool.map(trial, jobs))
        false_alarms = ask("9000/issues")["crons"]
        alone = abandoned(stamp)
    finally:
        docker("compose", "down")
    out = os.path.join(ROOT, "results", f"containers-{stamp}.json")
    with open(out, "w") as file:
        json.dump(
            {"trials": results, "false_alarms": false_alarms, "abandoned": alone}, file
        )
    for cause in CAUSES:
        rows = [r for r in results if r["cause"] == cause]
        print(
            f"{cause:11} runs {len(rows)}",
            f"exit codes {sorted({tuple(r['exit_codes']) for r in rows})}",
            f"repeats {sum(r['repeated'] > 0 for r in rows)}",
            f"steps lost {sum(r['missing'] > 0 for r in rows)}",
            f"wrong databases {sum(not r['database_correct'] for r in rows)}",
        )
    print(f"cron issues for jobs that were finished: {len(false_alarms)}")
    print(f"a death nobody took over was an issue after {alone['seconds']} s")
    print(out)


if __name__ == "__main__":
    main()
