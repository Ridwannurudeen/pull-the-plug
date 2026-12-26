"""What Sentry's stock integrations hold of a killed run: actions in the shop against tool spans.

python spike/stock_integrations.py controls     one whole run per framework, never killed
python spike/stock_integrations.py trials       20 SIGKILL and 10 SIGTERM per framework
No guard, no flush, no revival. Linux only. The model is the scripted one of
examples/framework_agents.py, slowed to the pace of a real one, so there is no model cost.
Needs SENTRY_DSN, SENTRY_AUTH_TOKEN and SENTRY_ORG.
"""

import asyncio
import collections
import http.client
import json
import platform
import random
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "examples"), str(ROOT / ".deps")]

import sentry_sdk  # noqa: E402

from plug import coder, revive  # noqa: E402
from plug.world import World  # noqa: E402

FRAMEWORKS = ("openai_agents", "pydantic_ai", "langgraph")
SIGKILLS, SIGTERMS = 20, 10
KILL_BETWEEN = (10, 55)  # seconds after the process starts; a whole run takes about 70
PARALLEL = 8
GRACE = 10  # seconds between SIGTERM and SIGKILL, as docker stop allows
# DeepSeek V4.1 Flash in results/performance.md: median 2.31 s, 95th percentile 4.56 s.
CHAT_MEDIAN, CHAT_SIGMA = 2.31, 0.413
REPLY = (0.5, 3.0)  # seconds the shop takes to answer after it acts, as in trials.py
READ_FOR = (20 * 60, 60 * 60)  # at least, at most, after the last run ended
# The network is probed on its own, whatever the runs do. A run is clean if every probe
# that overlapped its life got an answer this fast: a rule that cannot see the outcome.
PROBE_EVERY, PROBE_LIMIT = 3, 3.0  # seconds
HEALTHY_FIRST = 20  # fast probes in a row before the first run may start
TOOLS = {"script": "run_script", "changelog": "add_changelog"}


def note(run_id, event, **data):
    with open(coder.path_for(run_id, "sent"), "a") as out:
        out.write(json.dumps({"at": time.time(), "event": event, **data}) + "\n")


def agent(framework, run_id):
    """framework_agents.py as it is, paced, with a local note of what the SDK sent."""
    import framework_agents
    from sentry_sdk.transport import HttpTransport

    def think():
        return CHAT_MEDIAN * random.lognormvariate(0, CHAT_SIGMA)

    build = framework_agents.FRAMEWORKS[framework]

    def paced(tools):
        integrations, run = build(tools)
        inside = dict(zip(run.__code__.co_freevars, run.__closure__))
        if framework == "pydantic_ai":
            answer = inside["model"].cell_contents

            async def model(messages, info):
                await asyncio.sleep(think())
                return answer(messages, info)

            inside["model"].cell_contents = model
        elif framework == "openai_agents":
            scripted = inside["Scripted"].cell_contents
            get_response = scripted.get_response

            async def slow_response(self, *args, **kwargs):
                await asyncio.sleep(think())
                return await get_response(self, *args, **kwargs)

            scripted.get_response = slow_response
        else:
            scripted = inside["Scripted"].cell_contents
            generate = scripted._generate

            def slow_generate(self, *args, **kwargs):
                time.sleep(think())
                return generate(self, *args, **kwargs)

            scripted._generate = slow_generate
        return integrations, run

    framework_agents.FRAMEWORKS[framework] = paced

    class NotedWorld(World):
        def call(self, name, args, key=None):
            result = super().call(name, args, key)
            note(run_id, "tool_returned", tool=name)
            return result

    coder.world_for = lambda conversation_id, **_: NotedWorld(
        coder.path_for(conversation_id, "db"), REPLY
    )

    send_request, handle_response = (
        HttpTransport._send_request,
        HttpTransport._handle_response,
    )

    def tool_spans(envelope):
        return [
            [span["span_id"], span["name"].removeprefix("execute_tool ")]
            for item in envelope.items
            if item.type == "span"
            for span in item.payload.json["items"]
            if span["name"].startswith("execute_tool ")
        ]

    def noted_send(self, body, headers, endpoint_type, envelope=None):
        note(run_id, "sending", tools=tool_spans(envelope))
        send_request(self, body, headers, endpoint_type, envelope)

    def noted_response(self, response, envelope):
        note(run_id, "answered", status=response.status, tools=tool_spans(envelope))
        handle_response(self, response=response, envelope=envelope)

    HttpTransport._send_request = noted_send
    HttpTransport._handle_response = noted_response
    sys.argv = ["framework_agents.py", "--framework", framework, "--run-id", run_id]
    framework_agents.main()


def lines(run_id):
    path = coder.path_for(run_id, "sent")
    return (
        [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []
    )


def trial(job):
    """Run one agent and stop it at its time. kill_after is None for a control."""
    run_id, framework, how, kill_after = job
    started = time.monotonic()
    with open(coder.path_for(run_id, "log"), "w") as out:
        process = subprocess.Popen(
            [sys.executable, __file__, "agent", framework, run_id],
            cwd=ROOT,
            stdout=out,
            stderr=out,
        )
        try:
            process.wait(timeout=kill_after)
            stopped_at = None
        except subprocess.TimeoutExpired:
            stopped_at = time.monotonic() - started
            process.send_signal(getattr(signal, how))
            try:
                process.wait(timeout=GRACE)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
    ended = time.monotonic() - started
    row = {
        "run": run_id,
        "started_at": time.time() - ended,
        "framework": framework,
        "signal": how,
        "kill_after": kill_after,
        "stopped_at": stopped_at,
        "seconds_from_signal_to_exit": stopped_at and round(ended - stopped_at, 3),
        "exit": process.returncode,
        "ended_at": time.time(),
    }
    print(json.dumps(row), flush=True)
    return row


def probe():
    """One new connection to Sentry: when it began, and how long it took or None."""
    began, clock = time.time(), time.monotonic()
    try:
        with urllib.request.urlopen("https://sentry.io/api/0/", timeout=15) as answer:
            answer.read()
    except (OSError, http.client.HTTPException):
        return began, time.time(), None
    return began, time.time(), time.monotonic() - clock


def fast(result):
    return result[2] is not None and result[2] <= PROBE_LIMIT


def keep_probing(probes, stop):
    while not stop.is_set():
        probes.append(probe())
        stop.wait(PROBE_EVERY)


def wait_for_network():
    streak = 0
    while streak < HEALTHY_FIRST:
        result = probe()
        streak = streak + 1 if fast(result) else 0
        print(
            "  probe", result[2] and round(result[2], 2), "streak", streak, flush=True
        )
        time.sleep(PROBE_EVERY)


def read(run_id):
    """Sentry's spans for a run, or None when it did not answer this time."""
    try:
        return revive.fetch(run_id)
    except (OSError, http.client.HTTPException) as error:
        if isinstance(error, urllib.error.HTTPError) and error.code < 429:
            raise
        print("  no answer for", run_id, error, flush=True)
        return None


def accepted(run_id):
    """The tool spans Sentry answered 200 for."""
    return {
        span_id
        for e in lines(run_id)
        if e["event"] == "answered" and e["status"] == 200
        for span_id, _ in e["tools"]
    }


def tool_ids(spans):
    return {
        s["span_id"] for s in spans if s.get("gen_ai.operation.name") == "execute_tool"
    }


def read_all(rows):
    """Read every run again and again; the last answer counts."""
    start = time.time()
    held, read_at, sweeps = {}, {}, []
    while True:
        with ThreadPoolExecutor(4) as pool:
            answers = list(pool.map(lambda r: read(r["run"]), rows))
        for row, spans in zip(rows, answers):
            if spans is not None:
                held[row["run"]] = spans
                read_at[row["run"]] = time.time() - start
        waiting = [
            r["run"]
            for r in rows
            if not accepted(r["run"]) <= tool_ids(held.get(r["run"], []))
        ]
        elapsed = time.time() - start
        sweeps.append(
            {
                "seconds": round(elapsed),
                "unanswered": sum(a is None for a in answers),
                "tool_spans": sum(len(tool_ids(s)) for s in held.values()),
                "runs_missing_an_accepted_span": waiting,
            }
        )
        print(json.dumps(sweeps[-1]), flush=True)
        # Done when the last good answer for every run is late enough.
        late = all(read_at.get(r["run"], 0) > READ_FOR[0] for r in rows)
        if elapsed > READ_FOR[1] or (late and not waiting):
            return held, read_at, sweeps
        time.sleep(120)


def score(row, spans):
    """Actions the shop holds against tool spans Sentry holds, and where the rest went."""
    run_id = row["run"]
    database = coder.path_for(run_id, "db")
    effects = World(database, create=False).effects() if database.exists() else []
    acted = collections.Counter(TOOLS[kind] for kind, _, _, _ in effects)
    tools = {
        s["span_id"]: s["span.description"].removeprefix("execute_tool ")
        for s in spans
        if s.get("gen_ai.operation.name") == "execute_tool"
    }
    seen = collections.Counter(tools.values())
    noted = lines(run_id)
    returned = sum(
        e["event"] == "tool_returned" and e["tool"] != "read_plan" for e in noted
    )

    def ids(event, **match):
        return {
            span_id
            for e in noted
            if e["event"] == event and all(e[k] == v for k, v in match.items())
            for span_id, name in e["tools"]
            if name != "read_plan"
        }

    sending, answered = ids("sending"), ids("answered", status=200)
    missing = acted - seen
    return {
        **row,
        "actions": len(effects),
        "tool_spans": sum(seen[t] for t in TOOLS.values()),
        "missing": sum(missing.values()),
        "extra_spans": sum((seen - acted)[t] for t in TOOLS.values()),
        "last_action_missing": bool(effects) and bool(missing[TOOLS[effects[-1][0]]]),
        "spans_of_any_kind": len(spans),
        "actions_unanswered_at_kill": len(effects) - returned,
        "actions_answered_but_never_sent": returned - len(sending),
        "sent_without_an_answer": len(sending - answered),
        "accepted_but_not_in_sentry": len(answered - set(tools)),
        "statuses": sorted({e["status"] for e in noted if e["event"] == "answered"}),
    }


def main():
    if sys.argv[1] == "agent":
        return agent(*sys.argv[2:])
    stamp = time.strftime("%m%d-%H%M%S")
    controls = sys.argv[1] == "controls"
    if controls:
        planned = [("none", None)]
    else:
        rng = random.Random(stamp)
        planned = [
            (how, rng.uniform(*KILL_BETWEEN))
            for how, count in (("SIGKILL", SIGKILLS), ("SIGTERM", SIGTERMS))
            for _ in range(count)
        ]
    # Every framework gets the same kill times.
    jobs = [
        (f"stock-{stamp}-{framework}-{how.lower()}-{i}", framework, how, seconds)
        for i, (how, seconds) in enumerate(planned)
        for framework in FRAMEWORKS
    ]
    plan = {
        "written_at": time.time(),
        "platform": platform.platform(),
        "python": platform.python_version(),
        "sentry_sdk": sentry_sdk.VERSION,
        "model": "scripted",
        "chat_seconds": f"lognormal, median {CHAT_MEDIAN}, sigma {CHAT_SIGMA}",
        "shop_reply_seconds": REPLY,
        "parallel": PARALLEL,
        "grace_seconds": GRACE,
        "network_rule": f"clean = every probe during the run answered within {PROBE_LIMIT} s; "
        f"probe every {PROBE_EVERY} s; {HEALTHY_FIRST} fast probes in a row before the start",
        "jobs": jobs,
    }
    name = f"stock-integrations-{'controls-' if controls else ''}{stamp}"
    out = ROOT / "results" / f"{name}.json"
    # Written before any run starts: the kill times cannot be picked afterwards.
    (ROOT / "results" / f"{name}-plan.json").write_text(json.dumps(plan, indent=1))
    wait_for_network()
    probes, stop = [], threading.Event()
    prober = threading.Thread(target=keep_probing, args=(probes, stop))
    prober.start()
    with ThreadPoolExecutor(PARALLEL) as pool:
        rows = list(pool.map(trial, jobs))
    stop.set()
    prober.join()
    for row in rows:
        during = [
            p for p in probes if p[1] > row["started_at"] and p[0] < row["ended_at"]
        ]
        row["network_clean"] = all(map(fast, during))
    held, read_at, sweeps = read_all(rows)
    for row in rows:
        row["last_read_after_seconds"] = round(read_at.get(row["run"], 0))
    # The raw answers, so a count can be checked afterwards.
    coder.path_for(name, "held.json").write_text(json.dumps(held))
    results = [score(r, held.get(r["run"], [])) for r in rows]
    out.write_text(
        json.dumps(
            {**plan, "probes": probes, "reads": sweeps, "runs": results}, indent=1
        )
    )
    for how in dict.fromkeys(r["signal"] for r in results):
        for framework in FRAMEWORKS:
            for clean in (False, True):
                chosen = [
                    r
                    for r in results
                    if r["signal"] == how and r["framework"] == framework
                ]
                scored = [
                    r
                    for r in chosen
                    if (how == "none" or r["stopped_at"])
                    and (r["network_clean"] or not clean)
                ]
                print(
                    f"{how:8} {framework:14} {'clean network' if clean else 'all runs':13}",
                    f"started {len(chosen)} stopped {len(scored)}",
                    f"with an action {sum(r['actions'] > 0 for r in scored)}",
                    f"missing one or more {sum(r['missing'] > 0 for r in scored)}",
                    f"actions {sum(r['actions'] for r in scored)}",
                    f"missing {sum(r['missing'] for r in scored)}",
                )
    print(out)


if __name__ == "__main__":
    main()
