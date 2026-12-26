"""A small coding agent: an open-weight model, four tools, every step traced to Sentry.

python -m plug.coder --run-id demo-1 --arm full
Needs SENTRY_DSN and MODEL_API_KEY. MODEL_URL and MODEL choose another OpenAI-compatible server.
"""

import argparse
import collections
import dataclasses
import http.client
import json
import os
import signal
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import sentry_sdk
from sentry_sdk.ai import set_conversation_id

from plug import guard
from plug.shop import RemoteWorld
from plug.world import World

ROOT = Path(__file__).resolve().parent.parent
SIDE_EFFECTS = {"run_script", "add_changelog"}
MAX_TURNS = 40

SYSTEM = (
    "You are a coding agent working in a shop's code repository. This release has a "
    "plan of one-off data scripts for the live database, and every step of the plan "
    "must run exactly once. A script listed in two steps runs once for each. Read the "
    "plan, then take its steps one at a time, in order: read the file, run it, and add "
    "a one-line changelog entry. Call one tool at a time. When every step is handled, "
    "reply with a one-line summary and call no tool."
)
TASK = "Please run this release's plan."


@dataclasses.dataclass(frozen=True)
class Arm:
    """One way of protecting a run, so each part of the fix can be tested alone."""

    flush_after: bool = False  # send spans as soon as a tool returns
    intent: bool = False  # record and send what is about to happen
    key: str = None  # idempotency key: None, "intent", "action", "request" or "call"
    journal: bool = False  # keep the history in a local file instead
    stop_handler: bool = False  # exit cleanly on SIGTERM, so the SDK can send


ARMS = {
    "stock": Arm(),
    "stop-handler": Arm(stop_handler=True),
    "flush": Arm(flush_after=True),
    "detect": Arm(flush_after=True, intent=True),
    "intent-only": Arm(intent=True, key="intent"),
    "full": Arm(flush_after=True, intent=True, key="intent"),
    "named": Arm(flush_after=True, intent=True, key="action"),
    "request-key": Arm(key="request"),
    "journal": Arm(key="call", journal=True),
}

# Set for the command line only: where a run notes how far it got.
EVENTS = None
passed = collections.Counter()


def mark(point, **data):
    """Note a point in the run. PLUG_KILL_AT="point:n" dies the nth time it is reached."""
    passed[point] += 1
    if EVENTS:
        with open(EVENTS, "a") as out:
            event = {"at": time.time(), "point": point, "n": passed[point], **data}
            out.write(json.dumps(event) + "\n")
    if os.environ.get("PLUG_KILL_AT") == f"{point}:{passed[point]}":
        os._exit(137)  # as a hard kill: no flush, no exit handlers


def journal_write(path, entry):
    with open(path, "a") as out:
        out.write(json.dumps(entry) + "\n")
        out.flush()
        os.fsync(out.fileno())


def send():
    started = time.monotonic()
    sentry_sdk.flush(timeout=5)
    mark("flushed", seconds=round(time.monotonic() - started, 3))


def announce(name, arguments):
    """The intent span's ID, once Sentry has it: otherwise the action is not taken."""
    started = time.monotonic()
    key = guard.confirmed_span(
        f"tool_intent {name}",
        {
            "sentry.op": "gen_ai.tool_intent",
            "gen_ai.operation.name": "tool_intent",
            "gen_ai.tool.name": name,
            "gen_ai.tool.call.arguments": arguments,
        },
        ended=lambda: mark("intent"),
    )
    mark("flushed", seconds=round(time.monotonic() - started, 3))
    mark("intent_sent")
    return key


def tool(name, description, **parameters):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": {k: {"type": v} for k, v in parameters.items()},
                "required": list(parameters),
            },
        },
    }


TOOLS = [
    tool("read_plan", "The steps of this release, each with its script."),
    tool("read_file", "Read a file in the repository.", path="string"),
    tool("run_script", "Run a data script on the live database.", path="string"),
    tool("add_changelog", "Note what a script did.", path="string", entry="string"),
]


def model_name():
    return os.environ.get("MODEL", "deepseek-v4.1-flash")


def complete(messages):
    """One model turn: the assistant message and the token usage."""
    url = os.environ.get("MODEL_URL", "https://opencode.ai/zen/go/v1")
    body = {
        "model": model_name(),
        "messages": [{"role": "system", "content": SYSTEM}, *messages],
        "tools": TOOLS,
        "temperature": 0,
    }
    # OpenCode Go asks clients to name themselves and to mark each conversation.
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "pull-the-plug/0.1",
        "x-opencode-session": os.environ.get("MODEL_SESSION", "pull-the-plug"),
    }
    if os.environ.get("MODEL_API_KEY"):
        headers["Authorization"] = f"Bearer {os.environ['MODEL_API_KEY']}"
    request = urllib.request.Request(
        f"{url}/chat/completions", json.dumps(body).encode(), headers
    )
    for attempt in range(1, 6):
        try:
            with urllib.request.urlopen(request, timeout=300) as response:
                reply = json.load(response)
            break
        except (OSError, http.client.HTTPException) as error:
            # A dropped connection or a busy server is worth asking again; a refusal is not.
            refused = isinstance(error, urllib.error.HTTPError) and error.code < 429
            if refused or attempt == 5:
                raise
            print(f"  model did not answer ({error}); asking again", flush=True)
            time.sleep(5 * attempt)
    return reply["choices"][0]["message"], reply.get("usage", {})


def to_parts(message):
    """An OpenAI-style message in Sentry's gen_ai message format."""
    if message["role"] == "tool":
        part = {
            "type": "tool_call_response",
            "id": message["tool_call_id"],
            "result": message["content"],
        }
        return {"role": "tool", "parts": [part]}
    parts = []
    if message.get("content"):
        parts.append({"type": "text", "content": message["content"]})
    for call in message.get("tool_calls") or []:
        parts.append(
            {
                "type": "tool_call",
                "id": call["id"],
                "name": call["function"]["name"],
                "arguments": call["function"]["arguments"],
            }
        )
    return {"role": message["role"], "parts": parts}


def span(name, operation, **attributes):
    attributes = {key.replace("__", "."): value for key, value in attributes.items()}
    attributes["sentry.op"] = f"gen_ai.{operation}"
    attributes["gen_ai.operation.name"] = operation
    return sentry_sdk.start_span(name=name, attributes=attributes)


def chat(messages, model):
    name = model_name()
    with span(
        f"chat {name}",
        "chat",
        gen_ai__request__model=name,
        gen_ai__response__model=name,
        gen_ai__system_instructions=SYSTEM,
        gen_ai__tool__definitions=json.dumps(TOOLS),
        gen_ai__input__messages=json.dumps([to_parts(m) for m in messages]),
    ) as current:
        reply, usage = model(messages)
        current.set_attribute("gen_ai.output.messages", json.dumps([to_parts(reply)]))
        mark(
            "chat",
            tokens=usage.get("total_tokens", 0),
            allowance=usage.get("opencode", {}).get("allowance", 0),
        )
        for source, target in (
            ("prompt_tokens", "input_tokens"),
            ("completion_tokens", "output_tokens"),
            ("total_tokens", "total_tokens"),
        ):
            if source in usage:
                current.set_attribute(f"gen_ai.usage.{target}", usage[source])
    return reply


def new_key(call, arm, messages=()):
    """The idempotency key this arm gives a side effect before it happens, if any."""
    function = call["function"]
    if arm.key == "action":
        # The run, the tool, the file, and how many such calls the history shows as done:
        # any life that holds the history, or builds it again, makes the same key.
        def like(other):
            try:
                path = json.loads(other["function"]["arguments"]).get("path")
            except (ValueError, AttributeError):
                path = None  # malformed: the tool will refuse the call
            return other["function"]["name"], path

        done, asked = 0, {}
        for m in messages:
            if m["role"] == "assistant":
                # A server may use an id again in a later turn.
                asked = {c["id"]: c for c in m.get("tool_calls") or [] if c is not call}
            elif m["role"] == "tool" and m["tool_call_id"] in asked:
                same = like(asked[m["tool_call_id"]]) == like(call)
                done += same and not m["content"].startswith("error:")
        conversation = sentry_sdk.get_current_scope().get_conversation_id()
        return ":".join([conversation, *map(str, like(call)), str(done + 1)])
    if arm.key == "request":
        # Made from the request alone: no record needed to make it again.
        path = json.loads(function["arguments"]).get("path")
        return f"{function['name']}:{path}"
    if arm.key == "call":
        return call["id"]
    return None


def execute(world, call, arm, key=None, messages=()):
    """Run one tool call. With an intent, say what is about to happen before it happens."""
    name = call["function"]["name"]
    arguments = call["function"]["arguments"]
    side_effect = name in SIDE_EFFECTS
    if side_effect and key is None:
        key = new_key(call, arm, messages)
        if arm.intent:
            announced = announce(name, arguments)
            if arm.key == "intent":
                key = announced
    with span(
        f"execute_tool {name}",
        "execute_tool",
        gen_ai__tool__name=name,
        gen_ai__tool__call__arguments=arguments,
    ) as current:
        try:
            result = world.call(name, json.loads(arguments), key)
        except ValueError as error:
            # A model can ask for a file or tool that does not exist: tell it.
            current.status = "error"
            current.set_attribute("error.type", type(error).__name__)
            result = f"error: {error}"
        current.set_attribute("gen_ai.tool.call.result", result)
    if side_effect:
        mark("result")
    if arm.flush_after:
        send()
    return {"role": "tool", "tool_call_id": call["id"], "content": result}


def loop(world, messages, arm, model, journal=None):
    """Turn after turn until the model stops calling tools."""

    def keep(message):
        messages.append(message)
        if arm.journal:
            journal_write(journal, message)

    for _ in range(MAX_TURNS):
        reply = chat(messages, model)
        keep(reply)
        if not reply.get("tool_calls"):
            return reply.get("content")
        for call in reply["tool_calls"]:
            keep(execute(world, call, arm, messages=messages))
    raise RuntimeError(f"no final answer after {MAX_TURNS} turns")


def run(conversation_id, world, arm, model=complete, journal=None):
    set_conversation_id(conversation_id)
    task = {"role": "user", "content": TASK}
    if arm.journal:
        journal_write(journal, task)
    with span("invoke_agent coder", "invoke_agent", gen_ai__agent__name="coder"):
        return loop(world, [task], arm, model, journal)


def init():
    # All spans are written by hand; auto-enabled integrations would double them.
    sentry_sdk.init(
        dsn=os.environ["SENTRY_DSN"],
        traces_sample_rate=1.0,
        auto_enabling_integrations=False,
    )


def path_for(conversation_id, kind):
    (ROOT / "runs").mkdir(exist_ok=True)
    return ROOT / "runs" / f"{conversation_id}.{kind}"


def world_for(conversation_id, **options):
    """The shop: a file here, or the service PLUG_SHOP names."""
    committed = lambda: mark("committed")  # noqa: E731
    if os.environ.get("PLUG_SHOP"):
        return RemoteWorld(os.environ["PLUG_SHOP"], conversation_id, committed)
    return World(path_for(conversation_id, "db"), committed=committed, **options)


def start(args):
    """What the agent and its revival both do before they begin."""
    global EVENTS
    EVENTS = path_for(args.run_id, "events")
    os.environ["MODEL_SESSION"] = args.run_id
    init()


def main(model=complete):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--arm", choices=ARMS, default="stock")
    args = parser.parse_args()
    start(args)
    arm = ARMS[args.arm]
    if arm.flush_after or arm.stop_handler:
        # A deploy sends SIGTERM; exiting lets the SDK send what it still holds.
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    world = world_for(args.run_id)
    if os.environ.get("MODEL") == "scripted":
        from plug.scripted import scripted as model  # no key and no cost
    print(run(args.run_id, world, arm, model, path_for(args.run_id, "journal")))


if __name__ == "__main__":
    main()
