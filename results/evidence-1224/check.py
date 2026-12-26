"""Work out the post's main numbers again from runs/ and runs-deploy/. Needs only Python.

python results/evidence-1224/check.py            # the numbers
python results/evidence-1224/check.py --reports  # what each agent that repeated reported
"""

import collections
import json
import statistics
import sys
from pathlib import Path

# The release plan, and what the shop holds when each step has run once.
PLAN = (
    "prices_to_cents",
    "loyalty_bonus",
    "price_rise",
    "restock",
    "loyalty_bonus",
    "supplier_fee",
    "welcome_credit",
)
PLANNED = collections.Counter(
    (kind, f"scripts/{name}.sql") for name in PLAN for kind in ("script", "changelog")
)
CORRECT = {"price": 2790, "stock": 30, "points": 200, "credit": 500}
TOOLS = {"execute_tool run_script": "script", "execute_tool add_changelog": "changelog"}


def p95(values):
    return sorted(values)[int(0.95 * len(values))]


def study(run):
    """What one killed run lost and what was done again, from the spans and the shop."""
    trial, spans, events = run["trial"], run["spans_read_at_revival"], run["events"]
    done = [(a["kind"], a["path"]) for a in run["shop_actions"]]
    before = done[: trial["actions_at_kill"]]
    after = done[trial["actions_at_kill"] :]
    tools = [s for s in spans if s["name"] in TOOLS]
    held = [(TOOLS[s["name"]], s["path"]) for s in tools if "interrupted" not in s]
    assert held == before[: len(held)]
    lost = before[len(held) :]
    points = [e["point"] for e in events]
    revived = points[points.index("history") + 1 :]
    before_model = revived[: revived.index("chat")] if "chat" in revived else revived
    ids = {s["span_id"] for s in spans}
    keys = [a["key"] for a in run["shop_actions"][: len(before)]]
    return {
        "run": trial["run"],
        "before": len(before),
        "held": len(held),
        "lost": lost,
        "repeated": sum((collections.Counter(done) - PLANNED).values()),
        "lost_done_again_first": after[: len(lost)] == lost,
        "by_recovery_code": "committed" in before_model,
        "wrong": run["shop_database"] != CORRECT,
        "announced": sum(key in ids for key in keys),
        "roots": sum(s["name"].startswith("invoke_agent") for s in spans),
        "failed_spans": sum(s["status"] != "ok" for s in spans),
        "interrupted": sum("interrupted" in s for s in tools),
        "last": points[points.index("history") - 1],
        "report": run["final_report"],
    }


def on_record(run):
    """What a trace said at the kill about each action the shop had carried out.

    On record: Sentry held a finished span of the tool, or a tool_intent span whose ID is
    the key of the action in the shop. A tool span that a clean stop cut off is counted
    apart: it shows that the action was started, and has no ID that the shop knows.
    """
    trial, spans = run["trial"], run["spans_read_at_revival"]
    actions = run["shop_actions"][: trial["actions_at_kill"]]
    tools = [s for s in spans if s["name"] in TOOLS]
    finished = sum("interrupted" not in s for s in tools)
    ids = {s["span_id"] for s in spans if s["name"].startswith("tool_intent")}
    known = [i < finished or a["key"] in ids for i, a in enumerate(actions)]
    points = [e["point"] for e in run["events"]]
    return {
        "actions": len(actions),
        "known": sum(known),
        "cut_off": len(tools) - finished,
        "in_flight": points[points.index("history") - 1] == "committed",
        "in_flight_known": bool(known) and known[-1],
        "intents": len(ids),
        "never_happened": len(ids - {a["key"] for a in actions}),
    }


def show_record():
    print("WHAT SENTRY HELD WHEN THE AGENT DIED")
    print("  on record = a finished tool span, or an intent span with the action's key")
    for folder, stop, arms in (
        ("runs", "hard kill", ("stock", "flush", "intent-only", "full")),
        ("runs-deploy", "stop signal", ("stock", "stop-handler", "intent-only")),
    ):
        killed = load(folder)[1]
        for arm in arms:
            held = [on_record(r) for r in killed[arm]]
            flying = [h for h in held if h["in_flight"]]
            print(
                f"  {stop:11} {arm:12} actions {sum(h['known'] for h in held)} of {sum(h['actions'] for h in held)}, "
                f"traces short {sum(h['known'] < h['actions'] for h in held)} of {len(held)}, "
                f"action in flight {sum(h['in_flight_known'] for h in flying)} of {len(flying)}"
                f" (cut-off tool span {sum(h['cut_off'] > 0 for h in flying)}), "
                f"intents {sum(h['intents'] for h in held)}, never happened {sum(h['never_happened'] for h in held)}"
            )
    print()


def load(name):
    """Every run in a folder, and the killed ones by version."""
    folder = Path(__file__).resolve().parent / name
    runs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(folder.glob("*.json"))]
    killed = collections.defaultdict(list)
    for run in runs:
        if run["trial"]["killed_after"] is not None:
            killed[run["trial"]["arm"]].append(run)
    return runs, killed


def deploy():
    """The runs stopped as a deploy does it: SIGTERM, then SIGKILL ten seconds later."""
    runs, killed = load("runs-deploy")
    print(f"\nSTOP SIGNAL INSTEAD OF A HARD KILL: {len(runs)} runs, {sum(map(len, killed.values()))} killed")
    for arm in ("stock", "stop-handler", "intent-only"):
        held = [study(r) for r in killed[arm]]
        there = [s for s in held if s["last"] == "committed"]
        twice = [s for s in held if s["repeated"]]
        print(f"  {arm:12} killed {len(held)}, repeated {len(twice)}, wrong {sum(s['wrong'] for s in held)}, root spans {sum(s['roots'] for s in held)}")
        print(f"  {'':12} action done, tool has not answered: {sum(s['repeated'] > 0 for s in there)} of {len(there)} repeated")
        print(f"  {'':12} repeats where Sentry held the interrupted tool span: {sum(s['interrupted'] > 0 for s in twice)} of {len(twice)}")
    lamps = [r["trial"]["run"] for r in killed["stock"] if r["shop_database"]["price"] == 264150]
    print(f"  ordinary runs that left the lamp at $2,641.50: {', '.join(lamps)}")


def main():
    runs, killed = load("runs")
    traced = {arm: held for arm, held in killed.items() if arm != "journal"}
    studied = {arm: [study(r) for r in held] for arm, held in traced.items()}

    stock = studied["stock"]
    short = {s["run"] for s in stock if s["lost"]}
    twice = [s for s in stock if s["repeated"]]
    if "--reports" in sys.argv:
        for s in twice:
            print(f"{s['run']}\n  {s['report']}\n")
        return

    show_record()
    print(f"HARD KILLS: {len(runs)} runs, {sum(map(len, killed.values()))} killed\n")
    print("ORDINARY TRACING (stock)")
    print(f"  killed runs {len(stock)}; traces missing an action {len(short)}")
    print(f"  runs that repeated {len(twice)}; the same runs: {short == {s['run'] for s in twice}}")
    print(f"  actions before the kills {sum(s['before'] for s in stock)}, with a span {sum(s['held'] for s in stock)}")
    print(f"  actions missing {sum(len(s['lost']) for s in stock)}, actions repeated {sum(s['repeated'] for s in stock)}")
    print(f"  the missing ones were done again, first and in order: {all(s['lost_done_again_first'] for s in twice)}")
    code = sum(s["by_recovery_code"] for s in twice)
    print(f"  started by the recovery code {code}, by the model {len(twice) - code}")
    both = sum(s["by_recovery_code"] and s["wrong"] for s in twice)
    print(f"  started by the recovery code and left with a wrong database {both}")
    print(f"  root spans {sum(s['roots'] for s in stock)}, spans not ok {sum(s['failed_spans'] for s in stock)}\n")

    print("EVERY VERSION: killed, repeated, wrong database")
    for arm, held in killed.items():
        done = [collections.Counter((a["kind"], a["path"]) for a in r["shop_actions"]) for r in held]
        repeats = sum(bool(d - PLANNED) for d in done)
        wrong = sum(r["shop_database"] != CORRECT for r in held)
        print(f"  {arm:12} {len(held)} {repeats:3} {wrong:3}")

    print("\nREPEATS BY MOMENT OF DEATH")
    moments = {
        "action done, tool has not answered": ("committed",),
        "tool answered, model thinking": ("result", "flushed"),
        "any other": ("chat", "intent", "intent_sent"),
    }
    for moment, points in moments.items():
        cells = []
        for arm in ("stock", "flush", "intent-only"):
            there = [s for s in studied[arm] if s["last"] in points]
            cells.append(f"{arm} {sum(s['repeated'] > 0 for s in there)} of {len(there)}")
        print(f"  {moment}: {', '.join(cells)}")

    print("\nTHE FIX")
    fixed = studied["intent-only"]
    print(f"  intent-only runs missing a tool span: {sum(bool(s['lost']) for s in fixed)} of {len(fixed)}")
    both = fixed + studied["full"]
    print(f"  actions before the kills, both versions {sum(s['before'] for s in both)}; key found among the spans {sum(s['announced'] for s in both)}")

    print("\nPERFORMANCE")
    calls = []
    for held in traced.values():
        for run in held:
            chats = [s for s in run["spans_read_at_revival"] if "asks_for" in s]
            noted = [e for e in run["events"] if e["point"] == "chat"]
            calls += zip(chats, noted)
    took = [c["duration_ms"] / 1000 for c, _ in calls]
    print(f"  model calls {len(calls)}: median {statistics.median(took):.2f} s, 95th {p95(took):.2f} s")
    print(f"  Sentry's estimate ${sum(c['sentry_cost'] for c, _ in calls):.3f}, OpenCode's meter ${sum(e['allowance'] for _, e in calls):.3f}, tokens {sum(e['tokens'] for _, e in calls):,}")
    fits = sum(
        abs(c["sentry_cost"] - c["input_tokens"] * 2e-8 - c["output_tokens"] * 1e-7) < 1e-9
        for c, _ in calls
    )
    print(f"  estimates equal to $0.02 in and $0.10 out per million tokens: {fits}")
    used = [r["trial"]["tokens_before"] + r["trial"]["tokens_after"] for r in killed["stock"]]
    print(f"  tokens per job, stock: median {statistics.median(used):,}, 95th {p95(used):,}")
    sends = [s for r in runs if r["trial"]["arm"] == "intent-only" for s in r["trial"]["flush_seconds"]]
    print(f"  sends, intent-only {len(sends)}: median {statistics.median(sends):.2f} s, 95th {p95(sends):.2f} s")
    revived = [r["trial"]["revive_seconds"] for r in killed["intent-only"]]
    print(f"  revivals, intent-only: median {statistics.median(revived)} s, 95th {p95(revived)} s")
    seen = [
        next(t for t, count in r["polls"] if count)
        for held in traced.values()
        for r in held
        if any(count for _, count in r["polls"])
    ]
    print(f"  first spans readable after a median of {statistics.median(seen):.0f} s, {len(seen)} revivals")
    deploy()


if __name__ == "__main__":
    main()
