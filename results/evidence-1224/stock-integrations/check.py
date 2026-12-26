"""Work out what Sentry's stock integrations missed, from the files beside this one.

python results/evidence-1224/stock-integrations/check.py          # needs only Python
python results/evidence-1224/stock-integrations/check.py --runs   # and a line for each run

Each run lists the tool spans Sentry held after the kill and the actions in the shop's
database. The spans must match the first actions, in order, by tool and script; the actions
after them are the missing ones. In a separate check on time, one span of round 1 fails.
Some missing actions had been asked for in a model turn that Sentry did hold. That says what
the agent was about to do, not that it did it. For LangGraph Sentry held no model output.
Round 1 ran on a failing internet connection and overstates the loss; round 2 is the result.
"""

import collections
import json
import sys
from pathlib import Path

KINDS = {"execute_tool run_script": "script", "execute_tool add_changelog": "changelog"}
TOOLS = {"script": "run_script", "changelog": "add_changelog"}
FRAMEWORKS = ("openai_agents", "pydantic_ai", "langgraph")
# (signal, runs missing an action, runs, actions missing, actions)
PUBLISHED = {
    "controls": [("none", 0, 3, 0, 42)],
    "round-2": [("SIGKILL", 49, 60, 58, 440), ("SIGTERM", 26, 30, 34, 190)],
}


def missing(run):
    """The landed actions without a span: Sentry's spans must be the first ones, in order."""
    spans, actions = run["tool_spans_in_sentry"], run["shop_actions"]
    assert len({s["span_id"] for s in spans}) == len(spans)
    held = [(KINDS[s["name"]], s["path"]) for s in spans]
    assert held == [(a["kind"], a["path"]) for a in actions[: len(held)]], run["run"]
    return actions[len(held) :]


def asked(run):
    """How many of the missing actions a model turn that Sentry held had asked for."""
    asks = [tuple(a) for turn in run["chat_spans_in_sentry"] for a in turn["asks_for"] or []]
    done = [(TOOLS[a["kind"]], a["path"]) for a in run["shop_actions"]]
    # A stop can also cut off a run between the asking and the doing.
    both = min(len(asks), len(done))
    assert asks[:both] == done[:both], run["run"]
    return max(0, both - len(run["tool_spans_in_sentry"]))


def on_time(run):
    """How many spans were open at the moment their action landed."""
    pairs = zip(run["tool_spans_in_sentry"], run["shop_actions"])
    return sum(s["start"] <= a["at"] <= s["finish"] for s, a in pairs)


def main():
    for name in ("controls", "round-1-bad-network", "round-2"):
        path = Path(__file__).resolve().parent / f"{name}.json"
        runs = json.loads(path.read_text(encoding="utf-8"))
        rows = [(run, missing(run)) for run in runs]
        print(name)
        totals = []
        for signal in dict.fromkeys(run["signal"] for run in runs):
            for framework in (*FRAMEWORKS, "all"):
                chosen = [
                    (run, lost)
                    for run, lost in rows
                    if run["signal"] == signal and framework in (run["framework"], "all")
                ]
                short = sum(bool(lost) for _, lost in chosen)
                gone = sum(len(lost) for _, lost in chosen)
                actions = sum(len(run["shop_actions"]) for run, _ in chosen)
                print(
                    f"  {signal:8} {framework:14} runs missing an action {short} of {len(chosen)}, "
                    f"actions missing {gone} of {actions}"
                )
                if gone:
                    print(
                        f"  {'':23} of the missing, asked for in a turn Sentry held "
                        f"{sum(asked(run) for run, _ in chosen)}"
                    )
            totals.append((signal, short, len(chosen), gone, actions))
            per_run = collections.Counter(len(lost) for _, lost in chosen)
            print(f"  {'':8} missing per run {dict(sorted(per_run.items()))}")
        spans = sum(len(run["tool_spans_in_sentry"]) for run in runs)
        print(f"  spans open when their action landed: {sum(map(on_time, runs))} of {spans}")
        if "--runs" in sys.argv:
            for run, lost in rows:
                print(f"    {run['run']}: {len(lost)} of {len(run['shop_actions'])}")
        if name in PUBLISHED:
            assert len({run["run"] for run in runs}) == len(runs)
            assert totals == PUBLISHED[name], totals
            print("  equal to the published numbers")


if __name__ == "__main__":
    main()
