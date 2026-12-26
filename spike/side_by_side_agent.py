"""One turn with two tool calls at once, in three frameworks, then a like call again.

tests/test_side_by_side.py runs this; it needs a scripted model and no key.
The calls of one turn share a Sentry scope, so the current span is not always the one the
framework opened for the call that asks. Prints what the service did, as JSON.

fails  the refund is answered, the mail beside it raises, and the model asks for the same
       refund again on purpose: two refunds
late   the refund is given up on by the tool's own timeout and then answers, while the mail
       beside it is fine, and the model tries the refund again: one refund
quick  as late, beside a tool that is done at once
twice  the same refund twice in one turn and once more in the next: three refunds
both   refunds to two customers at once, one raises, then the other customer's again: two
       refunds to that customer, or a stop
"""

import argparse
import asyncio
import functools
import json
import os
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / ".deps"), str(ROOT / ".deps-frameworks")]

import certifi  # noqa: E402
import sentry_sdk  # noqa: E402
from sentry_sdk.ai import set_conversation_id  # noqa: E402

from plug import guard, sink  # noqa: E402

os.environ["PYDANTIC_AI_NO_BANNER"] = os.environ["PYDANTIC_AI_NO_VERSION_CHECK"] = "1"
os.environ.setdefault("SSL_CERT_FILE", certifi.where())
REFUND, MAIL, LOOK = ("refund", "ana"), ("mail", "ana"), ("look", "ana")
TURNS = {
    "fails": [[REFUND, MAIL], [REFUND]],
    "late": [[REFUND, MAIL], [REFUND]],
    "quick": [[LOOK, REFUND], [REFUND]],
    "twice": [[REFUND, REFUND], [REFUND]],
    "both": [[REFUND, ("refund", "ben")], [REFUND]],
}
FAILS = {"fails": MAIL, "both": ("refund", "ben")}
PATIENCE = 1.0  # the refund's own timeout in "late" and "quick"
did = {}  # what the service did, by key
asked = []  # every request it got


def request(action):
    """The service: each key once. Returns how long it takes to answer."""
    did.setdefault(guard.current_key(), " ".join(action))
    asked.append(action)
    first = asked.count(action) == 1
    if first and FAILS.get(args.scenario) == action:
        raise TimeoutError("no answer")
    if args.scenario in ("late", "quick"):
        return {REFUND: 1.5 * PATIENCE if first else 0, MAIL: 3 * PATIENCE}[action]
    return 0.1


def tools():
    """refund, mail and look, as plain or as async functions."""
    if args.kind == "async":

        async def refund(who: str) -> str:
            """Refund a customer."""
            await asyncio.sleep(request(("refund", who)))
            return "ok"

        async def mail(who: str) -> str:
            """Write to a customer."""
            await asyncio.sleep(request(("mail", who)))
            return "ok"

    else:

        def refund(who: str) -> str:
            """Refund a customer."""
            time.sleep(request(("refund", who)))
            return "ok"

        def mail(who: str) -> str:
            """Write to a customer."""
            time.sleep(request(("mail", who)))
            return "ok"

    async def look(who: str) -> str:
        """Look a customer up. Not guarded: it changes nothing."""
        return who

    return [guard.guard(refund), guard.guard(mail), look]


def pydantic_ai(turns):
    from pydantic_ai import Agent, ModelRetry, Tool
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
    from pydantic_ai.models.function import FunctionModel
    from sentry_sdk.integrations.pydantic_ai import PydanticAIIntegration

    def model(messages, info):
        turn = sum(isinstance(m, ModelResponse) for m in messages)
        if turn == len(turns):
            return ModelResponse(parts=[TextPart("end")])
        calls = [ToolCallPart(name, {"who": who}) for name, who in turns[turn]]
        return ModelResponse(parts=calls)

    def told(tool):
        """A plain exception ends the run; this one is handed to the model."""
        if asyncio.iscoroutinefunction(tool):

            @functools.wraps(tool)
            async def call(*args, **kwargs):
                try:
                    return await tool(*args, **kwargs)
                except TimeoutError as error:
                    raise ModelRetry(str(error))

        else:

            @functools.wraps(tool)
            def call(*args, **kwargs):
                try:
                    return tool(*args, **kwargs)
                except TimeoutError as error:
                    raise ModelRetry(str(error))

        return call

    def run():
        patience = PATIENCE if args.scenario in ("late", "quick") else None
        refund, *others = map(told, tools())
        given = [Tool(refund, timeout=patience), *map(Tool, others)]
        return Agent(FunctionModel(model), tools=given, retries=3).run_sync("go").output

    return [PydanticAIIntegration()], run


def openai_agents(turns):
    from agents import Agent, Runner, function_tool, set_tracing_disabled
    from agents.items import ModelResponse
    from agents.models.interface import Model
    from agents.usage import Usage
    from openai.types.responses import (
        ResponseFunctionToolCall,
        ResponseOutputMessage,
        ResponseOutputText,
    )
    from sentry_sdk.integrations.openai_agents import OpenAIAgentsIntegration

    def in_a_thread(tool):
        """The SDK's timeout takes async tools only: this one waits for a plain function."""

        @functools.wraps(tool)
        async def call(who: str) -> str:
            return await asyncio.to_thread(tool, who)

        return call

    left = iter([*turns, None])  # the SDK copies the model, so it cannot count for itself

    class Scripted(Model):
        async def get_response(self, *args, **kwargs):
            turn = next(left)
            if turn is None:
                text = ResponseOutputText(
                    type="output_text", text="end", annotations=[]
                )
                output = [
                    ResponseOutputMessage(
                        id="m",
                        type="message",
                        role="assistant",
                        status="completed",
                        content=[text],
                    )
                ]
            else:
                output = [
                    ResponseFunctionToolCall(
                        type="function_call",
                        call_id=uuid.uuid4().hex,
                        name=name,
                        arguments=json.dumps({"who": who}),
                    )
                    for name, who in turn
                ]
            return ModelResponse(output=output, usage=Usage(), response_id=None)

        def stream_response(self, *args, **kwargs):
            raise NotImplementedError("this script does not stream")

    set_tracing_disabled(True)

    def run():
        refund, *others = tools()
        patience = PATIENCE if args.scenario in ("late", "quick") else None
        if patience and args.kind == "sync":
            refund = in_a_thread(refund)
        given = [function_tool(refund, timeout=patience), *map(function_tool, others)]
        agent = Agent(name="agent", model=Scripted(), tools=given)
        return Runner.run_sync(agent, "go").final_output

    return [OpenAIAgentsIntegration()], run


def langgraph(turns):
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage
    from langchain_core.outputs import ChatGeneration, ChatResult
    from langgraph.prebuilt import ToolNode, create_react_agent
    from sentry_sdk.integrations.langchain import LangchainIntegration
    from sentry_sdk.integrations.langgraph import LanggraphIntegration

    class Scripted(BaseChatModel):
        @property
        def _llm_type(self):
            return "scripted"

        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            turn = sum(isinstance(m, AIMessage) for m in messages)
            calls = [
                {"name": name, "args": {"who": who}, "id": uuid.uuid4().hex}
                for name, who in (turns[turn] if turn < len(turns) else [])
            ]
            message = AIMessage(content="" if calls else "end", tool_calls=calls)
            return ChatResult(generations=[ChatGeneration(message=message)])

    def run():
        agent = create_react_agent(
            Scripted(), ToolNode(tools(), handle_tool_errors=True)
        )
        go = {"messages": [("user", "go")]}
        state = (
            asyncio.run(agent.ainvoke(go)) if args.kind == "async" else agent.invoke(go)
        )
        return state["messages"][-1].content

    return [LangchainIntegration(), LanggraphIntegration()], run


FRAMEWORKS = {f.__name__: f for f in (openai_agents, pydantic_ai, langgraph)}


def main():
    global args
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--framework", choices=FRAMEWORKS, required=True)
    parser.add_argument("--kind", choices=("sync", "async"), required=True)
    parser.add_argument("--scenario", choices=TURNS, required=True)
    args = parser.parse_args()
    integrations, run = FRAMEWORKS[args.framework](TURNS[args.scenario])
    sentry_sdk.init(
        dsn=sink.start(),
        traces_sample_rate=1.0,
        auto_enabling_integrations=False,
        integrations=integrations,
    )
    set_conversation_id(f"side-{uuid.uuid4().hex}")
    try:
        end = run()
    except guard.Stop as stop:
        end = type(stop).__name__
    print(json.dumps({"end": end, "did": sorted(did.values()), "asked": len(asked)}))


if __name__ == "__main__":
    main()
