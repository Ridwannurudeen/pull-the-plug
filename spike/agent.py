"""Fake agent for the kill test: no model, real Sentry spans, a ledger of side effects."""

import argparse
import asyncio
import json
import os
import random
import signal
import sys

import sentry_sdk
from sentry_sdk.ai import set_conversation_id

PAYLOAD = "x" * 2048


def record(ledger, step, event):
    with open(ledger, "a") as f:
        f.write(json.dumps({"step": step, "event": event}) + "\n")
        f.flush()
        os.fsync(f.fileno())


def messages(role, text):
    return json.dumps([{"role": role, "parts": [{"type": "text", "content": text}]}])


def span(name, op, operation, run_id, step=None, **attributes):
    attributes.update(
        {"sentry.op": op, "gen_ai.operation.name": operation, "spike.run": run_id}
    )
    if step is not None:
        attributes["spike.step"] = step
    return sentry_sdk.start_span(name=name, attributes=attributes)


async def run_agent(run_id, steps, seed, fix, ledger):
    rng = random.Random(seed)
    set_conversation_id(run_id)
    with span("invoke_agent spike", "gen_ai.invoke_agent", "invoke_agent", run_id):
        for step in range(steps):
            with span(
                "chat fake-model",
                "gen_ai.chat",
                "chat",
                run_id,
                step,
                **{
                    "gen_ai.request.model": "fake-model",
                    "gen_ai.input.messages": messages("user", PAYLOAD),
                },
            ) as chat:
                await asyncio.sleep(rng.uniform(0.2, 1.5))
                chat.set_attribute(
                    "gen_ai.output.messages", messages("assistant", PAYLOAD)
                )

            if fix:
                with span(
                    "tool_intent send_message",
                    "gen_ai.tool_intent",
                    "tool_intent",
                    run_id,
                    step,
                    **{
                        "gen_ai.tool.name": "send_message",
                        "gen_ai.tool.call.arguments": json.dumps({"step": step}),
                    },
                ):
                    pass
                sentry_sdk.flush(timeout=2)

            with span(
                "execute_tool send_message",
                "gen_ai.execute_tool",
                "execute_tool",
                run_id,
                step,
                **{
                    "gen_ai.tool.name": "send_message",
                    "gen_ai.tool.call.arguments": json.dumps({"step": step}),
                },
            ) as tool:
                record(
                    ledger, step, "effect"
                )  # the message is out; the reply is still coming
                await asyncio.sleep(rng.uniform(0.2, 3.0))
                tool.set_attribute("gen_ai.tool.call.result", "sent")
            record(ledger, step, "ended")
            if fix:
                sentry_sdk.flush(timeout=2)


def server(run_args):
    """The same agent as a background task inside Uvicorn, as in a deployed service."""
    import uvicorn

    tasks = []

    async def app(scope, receive, send):
        if scope["type"] != "lifespan":
            return
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                tasks.append(asyncio.create_task(run_agent(*run_args)))
                await send({"type": "lifespan.startup.complete"})
            else:
                await send({"type": "lifespan.shutdown.complete"})
                return

    uvicorn.run(app, port=0, log_level="warning", lifespan="on")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dsn", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--ledger", required=True)
    parser.add_argument("--steps", type=int, default=15)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--fix", action="store_true")
    parser.add_argument("--serve", action="store_true")
    args = parser.parse_args()

    # Auto-enabled integrations import every AI library on the machine; all spans here are manual.
    sentry_sdk.init(
        dsn=args.dsn, traces_sample_rate=1.0, auto_enabling_integrations=False
    )
    run_args = (args.run_id, args.steps, args.seed, args.fix, args.ledger)
    if args.serve:
        server(run_args)
        return
    if args.fix:
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    asyncio.run(run_agent(*run_args))


if __name__ == "__main__":
    main()
