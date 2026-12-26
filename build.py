"""Build the replay page from the recorded runs. Reads files only: no network, no keys.

pip install -r requirements.txt
python site/build.py

Writes site/data.js and site/index.html. It stops if the recordings do not agree with
each other, so a figure on the page is one the files support.
"""

import json
import re
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

SITE = Path(__file__).resolve().parent
ROOT = SITE.parent
RUNS = ROOT / "runs" / "linux-1224"
RESULTS = ROOT / "results" / "trials-1224-200.json"
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT))

from plug import revive  # noqa: E402
from plug.world import CORRECT, PLAN, SCRIPTS, World  # noqa: E402

DEPLOY_RUNS = ROOT / "runs" / "linux-1224-deploy"
DEPLOY_RESULTS = ROOT / "results" / "trials-1224-deploy-60.json"
LEAD = "094915-9"  # the kill the page opens on
SIDES = {"plain": "stock", "intent": "intent-only"}
STEPS = [(kind, path) for _, path in PLAN for kind in ("script", "changelog")]
TOOL_OF = {"script": "run_script", "changelog": "add_changelog"}
REPOSITORY = "https://github.com/Ridwannurudeen/pull-the-plug"  # the one link the page may hold
PRIVATE = re.compile(
    r"sntry|ingest|bearer|https?://|[A-Za-z]:\\|/home/|/mnt/|/root/|[\w.+-]+@[\w-]+\.\w+",
    re.IGNORECASE,
)


def check(condition, message):
    if not condition:
        raise SystemExit(f"stopped: {message}")


def read_only(path):
    return sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)


def changes(actions):
    """What each action did to the shop, from running the recorded scripts again."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        shop = World(Path(folder) / "again.db")
        before = shop.state()
        for action in actions:
            if action["kind"] == "script":
                db = shop._connect()
                db.execute(SCRIPTS[action["path"]])
                db.commit()
                db.close()
            after = shop.state()
            action["change"] = [
                [name, before[name], after[name]]
                for name in after
                if after[name] != before[name]
            ]
            before = after
    return before


def claim_of(runs, run):
    """The revived agent's last message: what it printed before the action count."""
    lines = (runs / f"{run}.log").read_text(encoding="utf-8").splitlines()
    end = max(i for i, line in enumerate(lines) if line.startswith("actions: "))
    # Progress notes are indented by two spaces; the message follows the last of them.
    start = max((i for i in range(end) if lines[i].startswith("  ")), default=-1) + 1
    return "\n".join(lines[start:end]).strip()


def side(trial, runs=RUNS):
    run = trial["run"]
    spans = json.loads((runs / f"{run}.read.json").read_text(encoding="utf-8"))
    spans.sort(key=lambda s: float(s["precise.start_ts"]))
    check(len(spans) == trial["spans_held"], f"{run}: span count")
    events = [
        json.loads(line)
        for line in (runs / f"{run}.events").read_text(encoding="utf-8").splitlines()
    ]
    read = next(i for i, e in enumerate(events) if e["point"] == "history")

    db = read_only(runs / f"{run}.db")
    rows = db.execute("SELECT kind, name, key, at FROM effects ORDER BY id").fetchall()
    price, stock = db.execute("SELECT price, stock FROM products").fetchone()
    points, credit = db.execute("SELECT points, credit FROM customers").fetchone()
    db.close()
    final = dict(zip(CORRECT, (price, stock, points, credit)))
    check((final == CORRECT) == trial["database_correct"], f"{run}: database verdict")

    actions = [
        {"kind": kind, "path": path, "key": key, "at": at} for kind, path, key, at in rows
    ]
    check(changes(actions) == final, f"{run}: replayed scripts give another database")

    # The plan is a fixed list, so an action that is not its next step is a repeat.
    done = 0
    for action in actions:
        action["again"] = STEPS[done : done + 1] != [(action["kind"], action["path"])]
        done += not action["again"]
    check(done == len(STEPS), f"{run}: a step is missing")
    check(sum(a["again"] for a in actions) == trial["repeated"], f"{run}: repeats")

    before = actions[: trial["actions_at_kill"]]
    after = actions[trial["actions_at_kill"] :]
    check(all(a["at"] < events[read]["at"] for a in before), f"{run}: order before")
    check(all(a["at"] > events[read]["at"] - 1 for a in after), f"{run}: order after")

    # What the revived agent was given, worked out by the revival's own code.
    messages, pending = revive.rebuild(spans)
    known = sum(
        m["role"] == "tool" and re.match(r"(script|changelog) \S+: done$", m["content"])
        is not None
        for m in messages
    )
    held = {s["span_id"] for s in spans}
    check(len(pending) <= 1, f"{run}: more than one open call")
    asked = None
    for call, key in pending:
        path = json.loads(call["function"]["arguments"])["path"]
        asked = {"tool": call["function"]["name"], "path": path, "key": key}
        asked["landed"] = any(a["key"] == key for a in before) if key else None
    for index, action in enumerate(before):
        if index < known:
            action["trace"] = "result"
        elif action["key"] in held:
            action["trace"] = "intent"
        elif asked and (asked["tool"], asked["path"]) == (
            TOOL_OF[action["kind"]],
            action["path"],
        ):
            action["trace"] = "asked"
        else:
            action["trace"] = "nothing"
    unknown = [a for a in before if a["trace"] in ("asked", "nothing")]
    check(
        [(a["kind"], a["path"]) for a in unknown]
        == [(a["kind"], a["path"]) for a in after if a["again"]],
        f"{run}: the repeats are not the actions the trace lost",
    )

    # Work done before the revived model said anything was the recovery code's own.
    later = [e["point"] for e in events[read:]]
    turn = later.index("chat")
    recovered = later[:turn].count("committed")
    check(
        recovered == (asked is not None and not asked["landed"]),
        f"{run}: the recovery did something other than settle the open call",
    )
    for index, action in enumerate(after):
        action["recovery"] = index < recovered

    first = float(spans[0]["precise.start_ts"]) if spans else None
    return {
        "run": run,
        "actionsAtKill": len(before),
        "unanswered": sum(e["point"] == "committed" for e in events[:read])
        - sum(e["point"] == "result" for e in events[:read]),
        "readAfter": round(events[read]["at"] - events[read - 1]["at"]),
        "spans": [
            {
                "id": s["span_id"],
                "name": s["span.name"],
                "op": s["gen_ai.operation.name"],
                "path": json.loads(s.get("gen_ai.tool.call.arguments") or "{}").get(
                    "path"
                ),
                "start": round(float(s["precise.start_ts"]) - first, 3),
                "seconds": round(
                    float(s["precise.finish_ts"]) - float(s["precise.start_ts"]), 3
                ),
            }
            for s in spans
        ],
        "asked": asked,
        "before": [shown(a, first) for a in before],
        "after": [shown(a, first) for a in after],
        "claim": claim_of(runs, run),
        "final": final,
        "repeated": trial["repeated"],
        "correct": trial["database_correct"],
    }


def shown(action, first):
    return {
        "kind": action["kind"],
        "path": action["path"],
        "clock": time.strftime("%H:%M:%S", time.gmtime(action["at"])),
        "start": round(action["at"] - first, 3) if first else None,
        "change": action["change"],
        "again": action["again"],
        "trace": action.get("trace"),
        "recovery": action.get("recovery", False),
        "key": action["key"],
    }


def totals(trials):
    arms = {}
    for trial in trials:
        row = arms.setdefault(
            trial["arm"], {"started": 0, "killed": 0, "wrong": 0, "repeated": 0}
        )
        row["started"] += 1
        if trial["killed_after"]:
            row["killed"] += 1
            row["wrong"] += not trial["database_correct"]
            row["repeated"] += trial["repeated"] > 0
    return arms


def never_above(runs):
    """The highest rate, in percent, that still gives no repeat in this many runs 5% of the time."""
    return f"{(1 - 0.05 ** (1 / runs)) * 100:.1f}"


def deploys():
    """The totals of the deploy-style stops, each killed run checked like the others."""
    batches = json.loads(DEPLOY_RESULTS.read_text(encoding="utf-8"))["batches"]
    check(
        {b["stop"] for b in batches} == {"SIGTERM, SIGKILL after 10 s"},
        "the deploy runs were stopped in another way",
    )
    trials = [t for b in batches for t in b["trials"]]
    for trial in trials:
        if trial["killed_after"]:
            run = side(trial, DEPLOY_RUNS)
            if trial["arm"] == "stop-handler":
                check(
                    (run["unanswered"] > 0) == (run["repeated"] > 0),
                    f"{run['run']}: the stop handler's repeats need another explanation",
                )
    return totals(trials)


def dollars(cents):
    return f"${cents / 100:,.2f}"


def main():
    batches = json.loads(RESULTS.read_text(encoding="utf-8"))["batches"]
    trials = {t["run"]: t for b in batches for t in b["trials"]}
    kills = []
    for run, trial in trials.items():
        if trial["arm"] != SIDES["plain"]:
            continue
        tail = run.split("-1224-")[1]
        pair = {name: trials[f"{arm}-1224-{tail}"] for name, arm in SIDES.items()}
        if all(t["killed_after"] for t in pair.values()):
            check(
                len({t["killed_after"] for t in pair.values()}) == 1,
                f"{tail}: kill times differ",
            )
            kills.append(
                {
                    "id": tail,
                    "seconds": trial["killed_after"],
                    **{name: side(t) for name, t in pair.items()},
                }
            )
    kills.sort(key=lambda k: k["seconds"])

    arms = totals(trials.values())
    deploy = deploys()

    data = {"lead": LEAD, "correct": CORRECT, "kills": kills}
    script = "window.REPLAY = " + json.dumps(data, separators=(",", ":")) + ";\n"

    lead = next(k for k in kills if k["id"] == LEAD)
    plain, intent = lead["plain"], lead["intent"]
    quote = "ran once each"
    check(quote in plain["claim"], "the headline quote is not in the recorded report")
    check(
        [a["path"] for a in plain["after"] if a["again"]]
        == ["scripts/prices_to_cents.sql"],
        "the headline names the wrong script",
    )
    extra = [s["op"] for s in intent["spans"]]
    for span in plain["spans"]:
        extra.remove(span["op"])
    check(extra == ["tool_intent"], "the lead pair differs by more than the intent")

    price = "lamp price (cents)"
    values = {
        "quote": quote,
        "claim": plain["claim"],
        "seconds": lead["seconds"],
        "wrong_price": dollars(plain["final"][price]),
        "right_price": dollars(intent["final"][price]),
        "plain_spans": len(plain["spans"]),
        "intent_spans": len(intent["spans"]),
        "pairs": len(kills),
        "kill_times": sum(len(b["kill_after_seconds"]) for b in batches),
        "started": len(trials),
        "model": " and ".join(sorted({b["model"] for b in batches})),
        "sdk": " and ".join(sorted({b["sentry_sdk"] for b in batches})),
        "plain_repeats": sum(k["plain"]["repeated"] > 0 for k in kills),
        "plain_wrong": sum(not k["plain"]["correct"] for k in kills),
        "by_recovery": sum(
            any(a["again"] and a["recovery"] for a in k["plain"]["after"]) for k in kills
        ),
        "saved": sum(
            any(a["trace"] == "intent" for a in k["intent"]["before"]) for k in kills
        ),
        "bound": never_above(arms["intent-only"]["killed"]),
        "deploy_bound": never_above(deploy["intent-only"]["killed"]),
        "deploy_started": sum(row["started"] for row in deploy.values()),
        "deploy_stopped": sum(row["killed"] for row in deploy.values()),
    }
    for arm, row in arms.items():
        for name, value in row.items():
            values[f"{arm}.{name}"] = value
    for arm, row in deploy.items():
        for name, value in row.items():
            values[f"deploy.{arm}.{name}"] = value
    page = re.sub(
        r"\{\{([\w.-]+)\}\}",
        lambda m: str(values[m.group(1)]),
        (SITE / "template.html").read_text(encoding="utf-8"),
    )
    for name, text in (("data.js", script), ("index.html", page)):
        found = PRIVATE.search(text.replace(REPOSITORY, ""))
        check(not found, f"{name} holds something private: {found and found.group()}")
        (SITE / name).write_text(text, encoding="utf-8", newline="\n")
    print(f"{len(kills)} pairs, {len(script) // 1024} KB of data", arms, "deploys", deploy)


if __name__ == "__main__":
    main()
