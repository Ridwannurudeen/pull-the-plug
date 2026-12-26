"""Kill the fake agent at random moments and compare its ledger with what was sent. Linux only."""

import json
import random
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from plug import sink

ROOT = Path(__file__).resolve().parent
RUNS = ROOT.parent / "runs"
# name: (runs, signal, extra agent flags)
SCENARIOS = {
    "control": (2, None, []),
    "sigkill": (20, signal.SIGKILL, []),
    "sigterm": (10, signal.SIGTERM, []),
    "sigterm_uvicorn": (10, signal.SIGTERM, ["--serve"]),
    "sigkill_fix": (20, signal.SIGKILL, ["--fix"]),
    "sigterm_fix": (10, signal.SIGTERM, ["--fix"]),
}


def one_run(dsn, out, name, index, sig, flags):
    run_id = f"{out.name}-{name}-{index}"
    ledger = out / f"{run_id}.jsonl"
    ledger.touch()
    rng = random.Random(run_id)
    process = subprocess.Popen(
        [
            sys.executable,
            str(ROOT / "agent.py"),
            "--dsn",
            dsn,
            "--run-id",
            run_id,
            "--ledger",
            str(ledger),
            "--seed",
            str(rng.randrange(10**6)),
            *flags,
        ],
        stderr=(out / f"{run_id}.err").open("w"),
    )
    if sig is None:
        process.wait(timeout=120)
    else:
        try:
            process.wait(timeout=rng.uniform(3, 30))
            raise RuntimeError(f"{run_id} ended before the kill")
        except subprocess.TimeoutExpired:
            process.send_signal(sig)
            process.wait(timeout=30)
    time.sleep(2)  # let the sink finish reading anything already on the wire

    events = [json.loads(line) for line in ledger.read_text().splitlines()]
    effects = {e["step"] for e in events if e["event"] == "effect"}
    ended = {e["step"] for e in events if e["event"] == "ended"}
    spans = [s for s in sink.SPANS if s["attributes"].get("spike.run") == run_id]
    op = lambda wanted: {
        s["attributes"].get("spike.step")
        for s in spans
        if s["attributes"]["sentry.op"] == wanted
    }
    tools = op("gen_ai.execute_tool")
    return {
        "scenario": name,
        "run": run_id,
        "exit": process.returncode,
        "side_effects": len(effects),
        "root_sent": bool(op("gen_ai.invoke_agent")),
        "finished_but_lost": len(ended - tools),
        "no_tool_span": len(effects - tools),
        "no_trace_at_all": len(effects - tools - op("gen_ai.tool_intent")),
    }


def main():
    out = RUNS / time.strftime("%H%M%S")
    out.mkdir(parents=True)
    dsn = sink.start()
    jobs = [
        (dsn, out, name, i, sig, flags)
        for name, (count, sig, flags) in SCENARIOS.items()
        for i in range(count)
    ]
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda job: one_run(*job), jobs))
    (out / "results.json").write_text(json.dumps(results, indent=1))

    columns = ["side_effects", "finished_but_lost", "no_tool_span", "no_trace_at_all"]
    print(
        f"{'scenario':<16}{'runs':>5}{'root sent':>11}"
        + "".join(f"{c:>19}" for c in columns)
    )
    for name in SCENARIOS:
        rows = [r for r in results if r["scenario"] == name]
        print(
            f"{name:<16}{len(rows):>5}{sum(r['root_sent'] for r in rows):>11}"
            + "".join(f"{sum(r[c] for r in rows):>19}" for c in columns)
        )
    print(
        "exit codes:",
        {
            n: sorted({r["exit"] for r in results if r["scenario"] == n})
            for n in SCENARIOS
        },
    )
    print("results:", out / "results.json")


if __name__ == "__main__":
    main()
