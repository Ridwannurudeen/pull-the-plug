"""Against a real Sentry project: what comes back, how fast, and how a killed run looks.

Reads SENTRY_DSN, SENTRY_AUTH_TOKEN, SENTRY_ORG and optionally SENTRY_URL from .env.
"""

import json
import os
import random
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / ".deps"))

import sentry_sdk  # noqa: E402
from sentry_sdk.ai import set_conversation_id  # noqa: E402

from agent import messages, span  # noqa: E402

SIZES_KB = [1, 2, 4, 8, 16, 32, 64, 128, 256]
POLLS = [5, 10, 20, 30, 60, 120]
ATTRIBUTES = [
    "gen_ai.input.messages",
    "gen_ai.output.messages",
    "gen_ai.tool.call.result",
]
# All fake: they only show what the server-side scrubber rewrites.
CANARIES = {
    "email": "canary.person@example.com",
    "bearer": "Bearer abcdefghijklmnopqrstuvwxyz0123456789",
    "card": "4242 4242 4242 4242",
    "password": "password=hunter2-canary",
    "api_key": '{"api_key": "canary-0000-1111-2222"}',
    "plain_state": '{"step": 7, "booking": "table for two"}',
}


def load_env():
    """Take the settings from the environment, or from .env when there is one."""
    path = ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            key, value = line.split("=", 1)
            os.environ[key.strip()] = value.strip().strip('"')


def fetch(conversation_id):
    base = os.environ.get("SENTRY_URL") or "https://sentry.io"
    url = (
        f"{base}/api/0/organizations/{os.environ['SENTRY_ORG']}/agents/conversations/"
        f"{urllib.parse.quote(conversation_id)}/?per_page=1000&statsPeriod=24h"
    )
    request = urllib.request.Request(
        url, headers={"Authorization": f"Bearer {os.environ['SENTRY_AUTH_TOKEN']}"}
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response)


def filler(size, seed):
    """Random words, so compression does not hide the envelope size limit."""
    rng = random.Random(seed)
    words = []
    length = 0
    while length < size:
        word = f"{rng.getrandbits(32):08x}"
        words.append(word)
        length += len(word) + 1
    return " ".join(words)[:size]


def poll(conversation_id, expected_ids):
    """Poll until every expected span is queryable; return the last answer and seconds taken."""
    started = time.monotonic()
    for wait in POLLS:
        time.sleep(max(0, wait - (time.monotonic() - started)))
        answer = fetch(conversation_id)
        seen = {s["span_id"] for s in answer["spans"]}
        elapsed = time.monotonic() - started
        print(
            f"  {elapsed:5.0f}s: {len(seen & expected_ids)}/{len(expected_ids)} spans"
        )
        if expected_ids <= seen:
            break
    return answer, elapsed


def payload_test(stamp):
    conversation_id = f"readback-{stamp}"
    set_conversation_id(conversation_id)
    sent = {}
    for kb in SIZES_KB:
        values = {name: filler(kb * 1024, f"{name}{kb}") for name in ATTRIBUTES}
        values["gen_ai.input.messages"] = messages(
            "user", values["gen_ai.input.messages"]
        )
        values["gen_ai.output.messages"] = messages(
            "assistant", values["gen_ai.output.messages"]
        )
        with span(
            "chat fake-model",
            "gen_ai.chat",
            "chat",
            conversation_id,
            **{
                "gen_ai.request.model": "fake-model",
                **{k: values[k] for k in ATTRIBUTES[:2]},
            },
        ) as chat:
            sent[chat.span_id] = (f"{kb} KB", {k: values[k] for k in ATTRIBUTES[:2]})
        with span(
            "execute_tool read",
            "gen_ai.execute_tool",
            "execute_tool",
            conversation_id,
            **{
                "gen_ai.tool.name": "read",
                "gen_ai.tool.call.result": values[ATTRIBUTES[2]],
            },
        ) as tool:
            sent[tool.span_id] = (f"{kb} KB", {ATTRIBUTES[2]: values[ATTRIBUTES[2]]})
        sentry_sdk.flush(
            timeout=10
        )  # one envelope per size, so one rejection costs one size
    text = messages("user", " | ".join(CANARIES.values()))
    with span(
        "chat canaries",
        "gen_ai.chat",
        "chat",
        conversation_id,
        **{"gen_ai.request.model": "fake-model", "gen_ai.input.messages": text},
    ) as chat:
        canary_id = chat.span_id
    sentry_sdk.flush(timeout=10)

    print(f"Test A, conversation {conversation_id}")
    answer, _ = poll(conversation_id, set(sent) | {canary_id})
    stored = {s["span_id"]: s for s in answer["spans"]}
    for span_id, (size, values) in sent.items():
        for name, value in values.items():
            got = stored.get(span_id, {}).get(name)
            verdict = (
                "whole"
                if got == value
                else "missing"
                if got is None
                else f"changed, {len(got)} chars"
            )
            print(f"  {size:>7} {name:<26} {verdict}")
    got = stored.get(canary_id, {}).get("gen_ai.input.messages") or ""
    print(
        "  canaries:",
        {
            name: "kept" if json.dumps(value)[1:-1] in got else "gone"
            for name, value in CANARIES.items()
        },
    )


def kill_and_revive(stamp):
    conversation_id = f"killed-{stamp}"
    ledger = ROOT / "runs" / f"{conversation_id}.jsonl"
    ledger.parent.mkdir(exist_ok=True)
    process = subprocess.Popen(
        [
            sys.executable,
            str(ROOT / "spike" / "agent.py"),
            "--dsn",
            os.environ["SENTRY_DSN"],
            "--run-id",
            conversation_id,
            "--ledger",
            str(ledger),
        ],
        env={**os.environ, "PYTHONPATH": str(ROOT / ".deps")},
    )
    time.sleep(20)
    process.kill()
    process.wait()
    print(f"\nTest C, conversation {conversation_id}: killed after 20 s; ledger:")
    print("  " + ledger.read_text().replace("\n", "\n  ").rstrip())
    time.sleep(45)  # give ingest time before reading the dead run
    dead = fetch(conversation_id)
    if not dead["spans"]:
        print("  the killed run returned NO spans")
        return
    print("  dead run:", [s["span.description"] for s in dead["spans"]])

    last = dead["spans"][-1]
    set_conversation_id(conversation_id)
    sentry_sdk.new_trace()
    link = {"trace_id": last["trace"], "span_id": last["span_id"]}
    with sentry_sdk.start_span(
        name="invoke_agent revived",
        links=[link],
        parent_span=None,
        attributes={
            "sentry.op": "gen_ai.invoke_agent",
            "gen_ai.operation.name": "invoke_agent",
        },
    ) as root:
        with span(
            "chat fake-model",
            "gen_ai.chat",
            "chat",
            conversation_id,
            **{
                "gen_ai.request.model": "fake-model",
                "gen_ai.input.messages": messages("user", "continue"),
            },
        ) as chat:
            ids = {root.span_id, chat.span_id}
    sentry_sdk.flush(timeout=10)
    answer, _ = poll(conversation_id, ids)
    print("  traces in the conversation:", len({s["trace"] for s in answer["spans"]}))
    print("  open and screenshot:", answer.get("webUrl"))


def main():
    load_env()
    stamp = time.strftime("%m%d-%H%M%S")
    sentry_sdk.init(
        dsn=os.environ["SENTRY_DSN"],
        traces_sample_rate=1.0,
        auto_enabling_integrations=False,
    )
    payload_test(stamp)
    kill_and_revive(stamp)


if __name__ == "__main__":
    main()
