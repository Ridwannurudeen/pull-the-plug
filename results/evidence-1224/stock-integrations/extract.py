"""Write the three data files here from the full run files of spike/stock_integrations.py.

python results/evidence-1224/stock-integrations/extract.py FOLDER [words that must not appear]

FOLDER holds the results/ and runs/ of the machine the runs were made on. It is not in the
repository. Only the fields named below are copied. Every file is scanned before any is
written, and one hit stops the extraction.
"""

import collections
import json
import re
import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from export import FORBIDDEN  # noqa: E402

SETS = {
    "controls": "stock-integrations-controls-1224-135500",
    "round-1-bad-network": "stock-integrations-1224-135935",
    "round-2": "stock-integrations-1224-144449",
}
KEPT = ("run", "framework", "signal", "kill_after", "stopped_at", "exit", "network_clean")


def path_of(arguments):
    return json.loads(arguments).get("path") if arguments else None


def span(held):
    """One span as Sentry returned it, without message text."""
    return {
        "span_id": held["span_id"],
        "trace": held["trace"],
        "name": held["span.name"],
        "path": path_of(held.get("gen_ai.tool.call.arguments")),
        "start": held["precise.start_ts"],
        "finish": held["precise.finish_ts"],
        "status": held["span.status"],
    }


def chat(held):
    """A model turn and the tools it asked for; None where Sentry holds no output."""
    kept = span(held)
    del kept["name"], kept["path"]  # in the OpenAI Agents SDK the name is a memory address
    output = held.get("gen_ai.output.messages")
    messages = json.loads(output) if output and output.startswith("[") else []
    kept["asks_for"] = [
        [part["name"], path_of(part["arguments"])]
        for message in messages  # none in a closing report, which is plain text
        for part in message.get("parts", [message])
        if "arguments" in part
    ]
    if not output:
        kept["asks_for"] = None
    return kept


def extract(folder, run, spans):
    spans = sorted(spans, key=lambda s: s["precise.start_ts"])
    kinds = collections.defaultdict(list)
    for held in spans:
        kinds[held.get("gen_ai.operation.name")].append(held)
    db = sqlite3.connect(f"{(folder / 'runs' / run['run']).as_uri()}.db?mode=ro", uri=True)
    actions = db.execute("SELECT kind, name, at FROM effects ORDER BY id").fetchall()
    db.close()
    return {
        **{key: run[key] for key in KEPT if key in run},
        "all_spans": {str(kind): len(held) for kind, held in kinds.items()},
        "tool_spans_in_sentry": list(map(span, kinds["execute_tool"])),
        "chat_spans_in_sentry": list(map(chat, kinds["chat"])),
        "shop_actions": [dict(zip(("kind", "path", "at"), action)) for action in actions],
    }


def layout(run):
    """JSON with one span or action to a line, to be read and compared by eye."""
    lists = [key for key, value in run.items() if isinstance(value, list)]
    head = json.dumps({key: run[key] for key in run if key not in lists})[1:-1]
    parts = [f" {{{head}"]
    for key in lists:
        rows = ",\n".join("   " + json.dumps(row) for row in run[key])
        parts.append(f'  "{key}": ' + (f"[\n{rows}\n  ]" if rows else "[]"))
    return ",\n".join(parts) + "\n }"


def main():
    folder, words = Path(sys.argv[1]).resolve(), sys.argv[2:]
    patterns = {**FORBIDDEN}
    if words:
        patterns["forbidden word"] = "|".join(map(re.escape, words))
    files = {}
    for name, stem in SETS.items():
        runs = json.loads((folder / "results" / f"{stem}.json").read_text())["runs"]
        held = json.loads((folder / "runs" / f"{stem}.held.json").read_text())
        blocks = [layout(extract(folder, run, held[run["run"]])) for run in runs]
        files[name] = "[\n" + ",\n".join(blocks) + "\n]\n"
    hits = [
        f"{name}: {what}"
        for name, content in files.items()
        for what, pattern in patterns.items()
        if re.search(pattern, content, re.IGNORECASE if what == "forbidden word" else 0)
    ]
    if hits:
        raise SystemExit("nothing written:\n" + "\n".join(hits))
    for name, content in files.items():
        (HERE / f"{name}.json").write_text(content, encoding="utf-8", newline="\n")
        print(f"{name}.json: {len(json.loads(content))} runs")


if __name__ == "__main__":
    main()
