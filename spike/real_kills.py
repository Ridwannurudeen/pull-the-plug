"""Hard kills against real Sentry, with and without the fix: what did each action leave behind?

Needs SENTRY_DSN, SENTRY_AUTH_TOKEN and SENTRY_ORG in the environment.
"""

import json
import os
import random
import subprocess
import sys
import time

import readback

ROOT = readback.ROOT
RUNS_EACH = 10
SETTLE = 300  # seconds; a killed run took about 100 s to become readable


def steps_in(spans, operation):
    return {
        json.loads(s["gen_ai.tool.call.arguments"])["step"]
        for s in spans
        if s["span.description"].startswith(operation)
    }


def main():
    stamp = time.strftime("%H%M%S")
    rng = random.Random(stamp)
    runs = []
    for fix in (False, True):
        for i in range(RUNS_EACH):
            run_id = f"{'fix' if fix else 'plain'}-{stamp}-{i}"
            ledger = ROOT / "runs" / f"{run_id}.jsonl"
            process = subprocess.Popen(
                [sys.executable, str(ROOT / "spike" / "agent.py")]
                + ["--dsn", os.environ["SENTRY_DSN"], "--run-id", run_id]
                + ["--ledger", str(ledger), "--steps", "40", "--seed", str(i)]
                + (["--fix"] if fix else []),
                env={**os.environ, "PYTHONPATH": str(ROOT / ".deps")},
            )
            runs.append((time.time() + rng.uniform(8, 30), process, run_id, fix))
    for deadline, process, _, _ in sorted(runs, key=lambda r: r[0]):
        time.sleep(max(0, deadline - time.time()))
        process.kill()
        process.wait()
    print(f"all killed; waiting {SETTLE} s for ingest", flush=True)
    time.sleep(SETTLE)

    results = []
    for _, _, run_id, fix in runs:
        ledger = ROOT / "runs" / f"{run_id}.jsonl"
        events = ledger.read_text().splitlines() if ledger.exists() else []
        done = {e["step"] for e in map(json.loads, events) if e["event"] == "effect"}
        spans = readback.fetch(run_id)["spans"]
        tools = steps_in(spans, "execute_tool")
        intents = steps_in(spans, "tool_intent")
        results.append(
            {
                "run": run_id,
                "fix": fix,
                "actions": len(done),
                "no_result_span": len(done - tools),
                "no_record_at_all": len(done - tools - intents),
                "spans": len(spans),
            }
        )
        print(results[-1], flush=True)
    (ROOT / "runs" / f"real-kills-{stamp}.json").write_text(json.dumps(results))
    for fix in (False, True):
        rows = [r for r in results if r["fix"] == fix]
        totals = {
            key: sum(r[key] for r in rows)
            for key in ("actions", "no_result_span", "no_record_at_all")
        }
        print("with fix" if fix else "without fix", f"{len(rows)} runs:", totals)


if __name__ == "__main__":
    main()
