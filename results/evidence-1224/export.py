"""Write the small public extract of the trials of 24 December from the full run files.

python results/evidence-1224/export.py [words that must not appear, such as an organisation name]

Reads runs/linux-1224/ (200 hard kills, written to runs/) and runs/linux-1224-deploy/ (60
stop signals, written to runs-deploy/). Neither is in the repository. Only the fields named
below are copied. Every file is scanned before any is written, and one hit stops the export.
"""

import json
import os
import re
import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
SETS = (  # full run files, results, extract
    ("linux-1224", "trials-1224-200.json", "runs"),
    ("linux-1224-deploy", "trials-1224-deploy-60.json", "runs-deploy"),
)
# What the SDK prints when a process exits cleanly. Not part of the agent's report.
SDK_NOTICE = ("Sentry is attempting to send", "Waiting up to", "Press Ctrl-")

FORBIDDEN = {
    "web address or DSN": r"https?://|sentry\.io|ingest",
    "token": r"\b(?:sntry\w_|sk-|ghp_|github_pat_|xox\w-|eyJ)|Bearer|api[_-]?key|DSN",
    "e-mail address": r"[\w.+-]+@[\w-]+\.\w+",
    "local path": r"[A-Za-z]:[\\/]|/home/|/mnt/|/Users/|/tmp/|\\Users",
    # Span IDs have 16 hex digits and trace IDs 32. Nothing else here is a long code.
    "unknown code": r"\b(?![0-9a-f]{32}\b)(?=\w*\d)(?=\w*[A-Za-z])[A-Za-z0-9]{20,}\b",
}


def span(held):
    """One span as Sentry returned it, without message text."""
    kept = {
        "span_id": held["span_id"],
        "trace": held["trace"],
        "name": held["span.name"],
        "start": held["precise.start_ts"],
        "duration_ms": held["span.duration"],
        "status": held["span.status"],
    }
    # A clean stop ends and sends the span it interrupts, without its output or result.
    answer = {"chat": "gen_ai.output.messages", "execute_tool": "gen_ai.tool.call.result"}
    needs = answer.get(held.get("gen_ai.operation.name"))
    if needs and held.get(needs) is None:
        kept["interrupted"] = True
    if held.get("gen_ai.operation.name") == "chat" and "interrupted" not in kept:
        kept["input_tokens"] = held["gen_ai.usage.input_tokens"]
        kept["output_tokens"] = held["gen_ai.usage.output_tokens"]
        kept["sentry_cost"] = held["gen_ai.cost.total_tokens"]
        kept["asks_for"] = [
            [part["name"], json.loads(part["arguments"]).get("path")]
            for message in json.loads(held["gen_ai.output.messages"])
            for part in message["parts"]
            if part["type"] == "tool_call"
        ]
    elif held.get("gen_ai.tool.call.arguments"):
        kept["path"] = json.loads(held["gen_ai.tool.call.arguments"]).get("path")
    return kept


def log(source, run):
    """What each poll of Sentry returned, and the agent's final report."""
    polls, report = [], []
    for line in (source / f"{run}.log").read_text(encoding="utf-8").splitlines():
        poll = re.match(r"\s*(\d+)s: Sentry has (\d+) spans", line)
        if poll:
            polls.append([int(poll[1]), int(poll[2])])
        elif line.startswith("actions:"):
            return polls, "\n".join(report)
        elif "did not answer" not in line and not line.startswith(SDK_NOTICE):
            report.append(line)
    return polls, None  # the run did not get as far as a report after a revival


def shop(source, run):
    db = sqlite3.connect(f"{(source / f'{run}.db').as_uri()}?mode=ro", uri=True)
    actions = [
        dict(zip(("kind", "path", "key", "at"), row))
        for row in db.execute("SELECT kind, name, key, at FROM effects ORDER BY id")
    ]
    price, stock = db.execute("SELECT price, stock FROM products").fetchone()
    points, credit = db.execute("SELECT points, credit FROM customers").fetchone()
    db.close()
    database = {
        "price": price,
        "stock": stock,
        "points": points,
        "credit": credit,
    }
    return actions, database


def extract(source, trial):
    run = trial["run"]
    read = source / f"{run}.read.json"
    spans = json.loads(read.read_text(encoding="utf-8")) if read.exists() else None
    events = (source / f"{run}.events").read_text().splitlines()
    polls, report = log(source, run)
    actions, database = shop(source, run)
    return {
        "trial": trial,
        "spans_read_at_revival": spans
        and [span(s) for s in sorted(spans, key=lambda s: s["precise.start_ts"])],
        "events": [json.loads(line) for line in events],
        "polls": polls,
        "final_report": report,
        "shop_actions": actions,
        "shop_database": database,
    }


def layout(held):
    """JSON with one span, event or action to a line, to be read and compared by eye."""
    parts = []
    for key, value in held.items():
        if value and key in ("spans_read_at_revival", "events", "shop_actions"):
            rows = ",\n".join("  " + json.dumps(row, ensure_ascii=False) for row in value)
            parts.append(f' "{key}": [\n{rows}\n ]')
        else:
            parts.append(f' "{key}": {json.dumps(value, ensure_ascii=False)}')
    return "{\n" + ",\n".join(parts) + "\n}\n"


def main():
    words = sys.argv[1:] + [os.environ.get("SENTRY_ORG", "")]
    patterns = {**FORBIDDEN}
    if any(words):
        patterns["forbidden word"] = "|".join(re.escape(w) for w in words if w)
    files = {
        f"{folder}/{trial['run']}": layout(extract(ROOT / "runs" / source, trial))
        for source, results, folder in SETS
        for batch in json.loads((ROOT / "results" / results).read_text())["batches"]
        for trial in batch["trials"]
    }
    hits = [
        f"{run}: {what}"
        for run, content in files.items()
        for what, pattern in patterns.items()
        if re.search(pattern, content, re.IGNORECASE if what == "forbidden word" else 0)
    ]
    if hits:
        raise SystemExit("nothing written:\n" + "\n".join(hits))
    for _, _, folder in SETS:
        (HERE / folder).mkdir(exist_ok=True)
    for run, content in files.items():
        (HERE / f"{run}.json").write_text(content, encoding="utf-8", newline="\n")
    size = sum(len(content.encode()) for content in files.values())
    print(f"{len(files)} runs, {size / 1e6:.1f} MB, clean for: {', '.join(patterns)}")


if __name__ == "__main__":
    main()
