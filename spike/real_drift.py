"""How often a real model, asked again after a crash, did something else.

python spike/real_drift.py
Reads the runs with DeepSeek V4.1 Flash that this project already has. No model and no
Sentry account.

restarts   The frameworks' runs of 23 December. The revived run starts the task again.
           Without the guard the shop holds what both runs did. With it, a revived run
           that made another call shows up as an error or as an action done twice. A
           call the shop refused fails the run in LangGraph and Pydantic AI, but the
           OpenAI Agents SDK tells the model, and that leaves no mark here.
continued  results/evidence-1224. The revived run goes on from its rebuilt conversation.
           Its events tell a turn that acted from one that read a file or reported.

The databases of the restarts are in runs/, which is not published. What they hold is in
the output, and is taken from there where a database is missing.
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from plug import coder  # noqa: E402
from plug.world import PLAN, World  # noqa: E402

RESULTS = coder.ROOT / "results"
OUT = RESULTS / "drift-real-runs.json"
ACTIONS = [[kind, path] for _, path in PLAN for kind in ("script", "changelog")]
# One letter for each turn of a whole run: R reads or reports, A acts.
WHOLE = "R" + "RAA" * len(PLAN) + "R"
# The turn that reads the script of step 5. Step 2 has the same one, so a model that
# remembers can skip it, and nothing else in the plan can be skipped without harm.
SECOND_READ = 1 + 3 * 4
SKIPPED = WHOLE[:SECOND_READ] + WHOLE[SECOND_READ + 1 :]


def restarts():
    """What the dead run and the revived one did, where no guard was in the way."""
    published = {run["run"]: run for run in json.loads(OUT.read_text())["restarts"]}
    for path in sorted(RESULTS.glob("frameworks-real-*.json")):
        stamp = path.stem.removeprefix("frameworks-real-")
        for row in json.loads(path.read_text()):
            if row["guard"]:
                continue
            n = row["killed_after_action"]
            run = f"fw-{stamp}-{row['framework']}-plain-{n}"
            held = coder.path_for(run, "db")
            if held.exists():
                did = [list(e[:3]) for e in World(held, create=False).effects()]
                yield {"run": run, "dead": did[:n], "revived": did[n:]}
            else:
                yield published[run]


def guarded():
    """How each guarded run ended; one that Sentry kept waiting never asked the model."""
    for path in sorted(RESULTS.glob("frameworks-*-1223-*.json")):
        for row in json.loads(path.read_text()):
            error = row.get("not_scored") or row["error"]
            if row.get("guard", True) and not error.startswith("paused"):
                yield {
                    "file": path.name,
                    "framework": row["framework"],
                    "killed_after_action": row["killed_after_action"],
                    "revived": "not_scored" not in row,
                    "repeated": row.get("repeated", 0),
                    "error": error.strip()[-300:],
                }


def letters(events):
    turns = []
    for event in events:
        if event["point"] == "chat":
            turns.append("R")
        elif event["point"] == "result" and turns:
            turns[-1] = "A"  # before any turn, it is plug/revive.py that acts
    return "".join(turns)


def continued():
    """The turns of each run before its kill and after its revival."""
    for folder in ("runs", "runs-deploy"):
        for path in sorted((RESULTS / "evidence-1224" / folder).glob("*.json")):
            run = json.loads(path.read_text(encoding="utf-8"))
            points = [event["point"] for event in run["events"]]
            split = points.index("history") if "history" in points else len(points)
            before, after = run["events"][:split], run["events"][split + 1 :]
            yield {
                "run": run["trial"]["run"],
                "before": letters(before),
                "after": letters(after),
            }


def second_reads(runs):
    """(run, revived, skipped) for each time a model came to step 5."""
    for run in runs:
        before, after = run["before"], run["after"]
        # Of the last turn before a kill, only an action that landed can be told.
        if len(before) > SECOND_READ + 1 or before[SECOND_READ:] == "A":
            yield run["run"], False, before[SECOND_READ] == "A"
        # With one turn fewer left, the file had been read before the kill.
        if len(after) >= len(WHOLE) - SECOND_READ:
            yield run["run"], True, not WHOLE.endswith(after)


def departed(run):
    """Whether a continued run did anything but the plan, a skipped second read aside."""
    before, after = run["before"], run["after"]
    planned = WHOLE.startswith(before[:-1]) or SKIPPED.startswith(before[:-1])
    return not (planned and (WHOLE.endswith(after) or SKIPPED.endswith(after)))


def counted(plain, held, runs):
    same = [
        [action[:2] for action in run["dead"] + run["revived"]]
        == ACTIONS[: len(run["dead"])] + ACTIONS
        for run in plain
    ]
    reworded = [
        [
            old[2] != new[2]
            for old, new in zip(run["dead"], run["revived"])
            if old[0] == "changelog"
        ]
        for run in plain
    ]
    revived = [run for run in held if run["revived"]]
    # Each framework run once, the dead one and the revived one apart. The OpenAI Agents
    # SDK leaves no mark of a refused call, so a wrong file name can only show in the rest.
    everyone = [run["run"].split("-")[3] for run in plain] * 2
    everyone += [run["framework"] for run in held + revived]
    refused = [run for run in held if "no such script" in run["error"]]
    reads = list(second_reads(runs))
    first = [skipped for _, again, skipped in reads if not again]
    later = [skipped for _, again, skipped in reads if again]
    return {
        "restarts without the guard": len(plain),
        "of which both runs took the plan's actions in its order": sum(same),
        "changelog entries written again": sum(map(len, reworded)),
        "of which in other words": sum(map(sum, reworded)),
        "restarts that had entries to write again": sum(map(bool, reworded)),
        "of which put at least one in other words": sum(map(any, reworded)),
        "restarts with the guard": len(revived),
        "of which with an error": sum(bool(run["error"]) for run in revived),
        "of which with a repeated action": sum(run["repeated"] > 0 for run in revived),
        "first runs that failed before their kill": len(held) - len(revived),
        "runs of a framework, dead and revived": len(everyone),
        "of which where a wrong file name would show": sum(
            framework != "openai_agents" for framework in everyone
        ),
        "of which named a file that does not exist": len(refused),
        "continued runs": sum(bool(run["after"]) for run in runs),
        "turns in them and in the runs before": sum(
            len(run["before"] + run["after"]) for run in runs
        ),
        "second reads due before a kill": len(first),
        "of which skipped before a kill": sum(first),
        "second reads due after a revival": len(later),
        "of which skipped after a revival": sum(later),
        "continued runs that departed in any other way": sum(map(departed, runs)),
    }


def main():
    plain, held, runs = list(restarts()), list(guarded()), list(continued())
    summary = counted(plain, held, runs)
    details = {"restarts": plain, "guarded": held, "continued": runs}
    OUT.write_text(json.dumps({"summary": summary, **details}))
    for name, number in summary.items():
        print(f"{number:6}  {name}")
    for run in held:
        if run["error"] or run["repeated"]:
            print(run)
    print([run for run, _, skipped in second_reads(runs) if skipped])
    print(OUT)


if __name__ == "__main__":
    main()
