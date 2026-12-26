"""Bring a dead run back from nothing but its Sentry conversation.

python -m plug.revive --run-id demo-1 --arm full
Needs SENTRY_DSN, SENTRY_AUTH_TOKEN and SENTRY_ORG.
"""

import argparse
import collections
import http.client
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

import sentry_sdk
from sentry_sdk.ai import set_conversation_id

from plug import coder, guard


def fetch(conversation_id):
    """The spans Sentry holds for a conversation, over as many pages as it takes."""
    base = os.environ.get("SENTRY_URL") or "https://sentry.io"
    url = (
        f"{base}/api/0/organizations/{os.environ['SENTRY_ORG']}/agents/conversations/"
        f"{urllib.parse.quote(conversation_id)}/?per_page=1000"
    )
    headers = {"Authorization": f"Bearer {os.environ['SENTRY_AUTH_TOKEN']}"}
    spans = []
    while url:
        request = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(request, timeout=60) as response:
            spans += json.load(response)["spans"]
            link = response.headers.get("Link", "")
        next_page = re.search(r'<([^>]+)>; rel="next"; results="true"', link)
        url = next_page.group(1) if next_page else None
    # A span that arrives between two pages can push another onto both.
    return list({s["span_id"]: s for s in spans}.values())


def settled(conversation_id, needs, quiet=60, empty=180, timeout=1200, pause=10):
    """Poll until no more spans have followed for `quiet` seconds.

    How late a span can arrive has no fixed limit, so quiet alone is a guess. `needs` is
    every key the services received from this run, or better a function that asks them for
    those: it is called at the end of the wait, so it also sees an action that landed
    during it. Nothing is returned until Sentry holds the intents behind all of them, and
    None if it never does. The newest key alone is enough only if the run made its calls
    one at a time, to one service: otherwise an earlier call can land last. It has no
    default: passing None says the service cannot tell. With plug.coder, whose key is the
    intent's span ID, an action whose intent is still unreadable can then run a second
    time. With @guard the key is the same either way, and what is lost is the check that
    the revived run repeats that action and not another. A run that died before it sent
    anything has no spans, ever: give up on it after `empty`.
    """

    def received():
        keys = needs() if callable(needs) else needs
        return {keys} if isinstance(keys, str) else set(keys or ()) - {None}

    started = changed = time.monotonic()
    spans = []
    while time.monotonic() - started < timeout:
        try:
            latest = fetch(conversation_id)
        except (OSError, http.client.HTTPException) as error:
            # A slow or refused read says nothing about the run: ask again. Silence only
            # counts from here, between reads that answered.
            if isinstance(error, urllib.error.HTTPError) and error.code < 429:
                raise
            print(f"  Sentry did not answer ({error}); asking again", flush=True)
            time.sleep(pause)
            changed = time.monotonic()
            continue
        if len(latest) != len(spans):
            spans, changed = latest, time.monotonic()
        elif time.monotonic() - changed >= (quiet if spans else empty):
            try:
                missing = guard.unannounced(received(), spans)
            except guard.Unmatchable:
                missing = None  # no wait can help, and recover() will say why
            if not missing:
                return spans
        print(
            f"  {time.monotonic() - started:4.0f}s: Sentry has {len(spans)} spans",
            flush=True,
        )
        time.sleep(pause)
    if needs:
        return None
    raise TimeoutError(f"Sentry did not settle within {timeout} s")


def from_parts(message):
    """Sentry's gen_ai message format back to the form the model takes."""
    parts = message["parts"]
    if message["role"] == "tool":
        return {
            "role": "tool",
            "tool_call_id": parts[0]["id"],
            "content": parts[0]["result"],
        }
    restored = {
        "role": message["role"],
        "content": "".join(p["content"] for p in parts if p["type"] == "text"),
    }
    calls = [
        {
            "id": p["id"],
            "type": "function",
            "function": {"name": p["name"], "arguments": p["arguments"]},
        }
        for p in parts
        if p["type"] == "tool_call"
    ]
    if calls:
        restored["tool_calls"] = calls
    return restored


def rebuild(spans, held=()):
    """The history Sentry can vouch for, and the tool calls it has no result for.

    Each open call comes with the idempotency key of its intent span, or None. An intent
    that is not for a call of the last model turn means a turn is missing, or that an
    earlier revival announced the call again: which key the shop has seen is then unknown.
    `held` is the keys the shop has: what it did before that turn must be in the history.
    """
    spans = sorted(spans, key=lambda s: float(s["precise.start_ts"]))
    # A clean stop ends and sends the span it interrupts: only a finished one has output.
    turns = [s for s in spans if s.get("gen_ai.output.messages")]
    messages, after = [{"role": "user", "content": coder.TASK}], spans
    if turns:
        last = turns[-1]
        messages = [
            from_parts(m)
            for key in ("gen_ai.input.messages", "gen_ai.output.messages")
            for m in json.loads(last[key])
        ]
        after = [
            s
            for s in spans
            if float(s["precise.start_ts"]) > float(last["precise.start_ts"])
        ]

    def called(span):
        return span.get("gen_ai.tool.name"), span.get("gen_ai.tool.call.arguments")

    def asked(call):
        return call["function"]["name"], call["function"]["arguments"]

    results = [s for s in after if s.get("gen_ai.tool.call.result") is not None]
    intents = [s for s in after if s.get("gen_ai.operation.name") == "tool_intent"]
    calls = messages[-1].get("tool_calls", [])
    acting = [c for c in calls if c["function"]["name"] in coder.SIDE_EFFECTS]
    if list(map(called, intents)) != list(map(asked, acting))[: len(intents)]:
        raise guard.Incomplete("the announced actions are not those of the last turn held")
    known = collections.Counter(
        asked(c) for m in messages[:-1] for c in m.get("tool_calls", [])
    )
    before = [s for s in spans if s["span_id"] in held and s not in after]
    if collections.Counter(map(called, before)) - known:
        raise guard.Incomplete("the shop did an action that the last turn held is without")
    # One life may not have seen what another did, so only the shop knows what is done.
    shared = intents and len({s["trace"] for s in (*intents, *results)}) > 1
    announces = any(s.get("gen_ai.operation.name") == "tool_intent" for s in spans)
    pending = []
    for call in calls:
        intent = intents.pop(0) if call in acting and intents else None
        key = intent and intent["span_id"]
        # One from before the intent is a later life's report of an earlier call.
        since = float(intent["precise.start_ts"]) if intent else 0
        result = next(
            (
                s
                for s in results
                if called(s) == asked(call) and float(s["precise.start_ts"]) >= since
            ),
            None,
        )
        if result:
            results.remove(result)
        if call in acting:
            if shared:
                result = None
            elif result and announces and key is None:
                # A later life reported it again for an earlier turn, or the intent is late.
                raise guard.Incomplete("Sentry has a result of an action but no intent")
        if result:
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": result["gen_ai.tool.call.result"],
                }
            )
        else:
            pending.append((call, key))
    return messages, pending


def from_journal(path):
    """The history and open calls a local journal holds: the usual alternative to a trace."""
    if not os.path.exists(path):
        return [{"role": "user", "content": coder.TASK}], []
    with open(path) as lines:
        messages = [json.loads(line) for line in lines]
    asked = [i for i, m in enumerate(messages) if m.get("tool_calls")]
    if not asked:
        return messages, []
    answered = {m.get("tool_call_id") for m in messages[asked[-1] :]}
    return messages, [
        (call, call["id"])
        for call in messages[asked[-1]]["tool_calls"]
        if call["id"] not in answered
    ]


def resume(conversation_id, spans, world, arm, model=coder.complete, journal=None):
    """Continue the run in a new trace of the same conversation."""
    if arm.journal:
        messages, pending = from_journal(journal)
    else:
        messages, pending = rebuild(spans, world.keys() if arm.key == "intent" else ())
    last = max(spans, key=lambda s: float(s["precise.start_ts"]), default=None)
    set_conversation_id(conversation_id)
    sentry_sdk.new_trace()
    with sentry_sdk.start_span(
        name="invoke_agent coder (revived)",
        parent_span=None,
        links=[{"trace_id": last["trace"], "span_id": last["span_id"]}] if last else [],
        attributes={
            "sentry.op": "gen_ai.invoke_agent",
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": "coder",
        },
    ):
        if last:
            guard.report_death(conversation_id, spans)
        for call, intent in pending:
            key = intent
            name = call["function"]["name"]
            if key and arm.intent and arm.key is None:
                # The trace shows it was started and nothing can say whether it landed.
                return f"paused: cannot tell whether {name} happened; a person must check"
            if key is None or arm.key == "action":
                key = coder.new_key(call, arm, messages)
            # An open call with a key: the service knows whether it happened.
            done = world.lookup(key) if key else None
            if done is None:
                # A call announced before is not announced again. Otherwise execute does
                # it, and makes the key.
                known = key if intent or arm.key != "action" else None
                message = coder.execute(world, call, arm, known, messages)
            else:
                with coder.span(
                    f"execute_tool {name}",
                    "execute_tool",
                    gen_ai__tool__name=name,
                    gen_ai__tool__call__arguments=call["function"]["arguments"],
                    gen_ai__tool__call__result=done,
                    plug__recovered=True,
                ):
                    pass
                coder.send()
                message = {"role": "tool", "tool_call_id": call["id"], "content": done}
            messages.append(message)
            if arm.journal:
                coder.journal_write(journal, message)
        if messages[-1]["role"] == "assistant" and not messages[-1].get("tool_calls"):
            return messages[-1]["content"]
        return coder.loop(world, messages, arm, model, journal)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--arm", choices=coder.ARMS, default="stock")
    args = parser.parse_args()
    coder.start(args)
    arm = coder.ARMS[args.arm]
    world = coder.world_for(args.run_id)
    needs = world.keys if arm.key == "intent" else None
    # PLUG_SPANS names a file of spans from the local receiver, in place of Sentry.
    held = os.environ.get("PLUG_SPANS")
    if held:
        with open(held) as file:
            spans = json.load(file)
    else:
        spans = [] if arm.journal else settled(args.run_id, needs)
    if spans is None:
        print("paused: Sentry never showed an action the shop saw; check by hand")
        return
    # What this revival saw, so that a wrong run can be explained afterwards.
    coder.path_for(args.run_id, "read.json").write_text(json.dumps(spans))
    coder.mark("history", spans=len(spans))
    journal = coder.path_for(args.run_id, "journal")
    model = coder.complete
    if os.environ.get("MODEL") == "scripted":
        from plug.scripted import scripted as model
    try:
        print(resume(args.run_id, spans, world, arm, model, journal))
    except guard.Incomplete as gap:
        print(f"paused: {gap}; check by hand")
    print(f"actions: {len(world.effects())}, done twice: {world.duplicates()}")


if __name__ == "__main__":
    main()
