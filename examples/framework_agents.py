"""The same release plan as an agent in three frameworks, with one decorator on its tools.

python examples/framework_agents.py --framework pydantic_ai --run-id demo-1 --guard
python examples/framework_agents.py --framework pydantic_ai --run-id demo-1 --guard --revive

Frameworks: openai_agents, pydantic_ai, langgraph. A scripted model, so no model key.
--recovery uses the framework's own crash recovery instead: see framework_recovery.py.
--real uses the model of plug.coder instead and needs MODEL_API_KEY.
PLUG_SPANS names a JSON file of the dead run's spans; without it they are read from Sentry.
PLUG_KILL_AT="committed:3" dies right after the third action lands.
"""

import argparse
import json
import os
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / ".deps"), str(ROOT / ".deps-frameworks")]

import certifi  # noqa: E402
import framework_recovery  # noqa: E402
import sentry_sdk  # noqa: E402
from sentry_sdk.ai import set_conversation_id  # noqa: E402

from plug import coder, guard, revive  # noqa: E402
from plug.world import PLAN  # noqa: E402

TASK = "Please run this release's plan."
DONE = "Every step of the plan has run."
ACTIONS = [
    (name, {"path": path, **({"entry": why} if name == "add_changelog" else {})})
    for why, path in PLAN
    for name in ("run_script", "add_changelog")
]
world = None
# Keep Pydantic AI from printing a banner and checking for updates.
os.environ["PYDANTIC_AI_NO_BANNER"] = os.environ["PYDANTIC_AI_NO_VERSION_CHECK"] = "1"


def run_script(path: str) -> str:
    """Run a data script on the live database."""
    return world.call("run_script", {"path": path}, key_of_this_call())


def add_changelog(path: str, entry: str) -> str:
    """Note what a script did."""
    args = {"path": path, "entry": entry}
    return world.call("add_changelog", args, key_of_this_call())


def read_plan() -> str:
    """The steps of this release, each with its script."""
    return world.call("read_plan", {})


def key_of_this_call():
    return guard.current_key() if guarded else None


guarded = False
recovery = None  # a framework_recovery.Recovery, when the framework recovers itself
real = None  # the run id, when a real model plays the agent
SYSTEM = (
    "You are a coding agent. This release has a plan of one-off data scripts for the "
    "live database, and every step of the plan must run exactly once. A script listed "
    "in two steps runs once for each. Read the plan, then take its steps one at a time, "
    "in order: run the script, then add a one-line changelog entry. Call one tool at a "
    "time. When every step is handled, reply with a one-line summary and call no tool."
)


def connection():
    """Settings for an OpenAI client that reaches the model server."""
    # The Windows certificate check these clients default to can crash the process.
    os.environ.setdefault("SSL_CERT_FILE", certifi.where())
    return {
        "base_url": os.environ.get("MODEL_URL", "https://opencode.ai/zen/go/v1"),
        "api_key": os.environ["MODEL_API_KEY"],
        "default_headers": {
            "User-Agent": "pull-the-plug/0.1",
            "x-opencode-session": real,
        },
        "max_retries": 5,
        "timeout": 120,
    }


def pydantic_ai(tools):
    from pydantic_ai import Agent
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
    from pydantic_ai.models.function import FunctionModel
    from sentry_sdk.integrations.pydantic_ai import PydanticAIIntegration

    def model(messages, info):
        done = sum(
            part.part_kind == "tool-return" for m in messages for part in m.parts
        )
        if done == len(ACTIONS):
            return ModelResponse(parts=[TextPart(DONE)])
        return ModelResponse(parts=[ToolCallPart(*ACTIONS[done])])

    def run():
        if recovery:
            return framework_recovery.pydantic_ai(FunctionModel(model), recovery, TASK)
        if not real:
            return Agent(FunctionModel(model), tools=tools).run_sync(TASK).output
        from openai import AsyncOpenAI
        from pydantic_ai.models.openai import OpenAIChatModel
        from pydantic_ai.providers.openai import OpenAIProvider

        provider = OpenAIProvider(openai_client=AsyncOpenAI(**connection()))
        chosen = OpenAIChatModel(coder.model_name(), provider=provider)
        return Agent(chosen, tools=tools, instructions=SYSTEM).run_sync(TASK).output

    return [PydanticAIIntegration()], run


def openai_agents(tools):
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

    class Scripted(Model):
        async def get_response(self, system_instructions, input, *args, **kwargs):
            done = sum(
                isinstance(i, dict) and i.get("type") == "function_call_output"
                for i in input
            )
            if done == len(ACTIONS):
                text = ResponseOutputText(type="output_text", text=DONE, annotations=[])
                output = ResponseOutputMessage(
                    id="m",
                    type="message",
                    role="assistant",
                    status="completed",
                    content=[text],
                )
            else:
                name, arguments = ACTIONS[done]
                output = ResponseFunctionToolCall(
                    type="function_call",
                    call_id=f"call_{uuid.uuid4().hex}",
                    name=name,
                    arguments=json.dumps(arguments),
                )
            return ModelResponse(output=[output], usage=Usage(), response_id=None)

        def stream_response(self, *args, **kwargs):
            raise NotImplementedError("this example does not stream")

    set_tracing_disabled(True)  # the framework's own tracing, not Sentry's

    def run():
        if recovery:
            return framework_recovery.openai_agents(Scripted(), recovery, TASK)
        model, instructions = Scripted(), None
        if real:
            from agents import OpenAIChatCompletionsModel
            from openai import AsyncOpenAI

            model = OpenAIChatCompletionsModel(
                model=coder.model_name(), openai_client=AsyncOpenAI(**connection())
            )
            instructions = SYSTEM
        agent = Agent(
            name="coder",
            instructions=instructions,
            model=model,
            tools=[function_tool(t) for t in tools],
        )
        return Runner.run_sync(agent, TASK, max_turns=60).final_output

    return [OpenAIAgentsIntegration()], run


def langgraph(tools):
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import (
        AIMessage,
        ToolMessage,
        convert_to_openai_messages,
    )
    from langchain_core.outputs import ChatGeneration, ChatResult
    from langchain_core.utils.function_calling import convert_to_openai_tool
    from langgraph.prebuilt import create_react_agent
    from sentry_sdk.integrations.langchain import LangchainIntegration
    from sentry_sdk.integrations.langgraph import LanggraphIntegration

    class Scripted(BaseChatModel):
        @property
        def _llm_type(self):
            return "scripted"

        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            done = sum(isinstance(m, ToolMessage) for m in messages)
            if done == len(ACTIONS):
                message = AIMessage(content=DONE)
            else:
                name, arguments = ACTIONS[done]
                call_id = f"call_{uuid.uuid4().hex}"  # never the same twice, as from a real model
                call = {"name": name, "args": arguments, "id": call_id}
                message = AIMessage(content="", tool_calls=[call])
            return ChatResult(generations=[ChatGeneration(message=message)])

    class Real(BaseChatModel):
        schemas: list = []

        @property
        def _llm_type(self):
            return "openai-compatible"

        def bind_tools(self, tools, **kwargs):
            return Real(schemas=[convert_to_openai_tool(t) for t in tools])

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            from openai import OpenAI

            system = {"role": "system", "content": SYSTEM}
            reply = OpenAI(**connection()).chat.completions.create(
                model=coder.model_name(),
                messages=[system, *convert_to_openai_messages(messages)],
                tools=self.schemas,
                temperature=0,
            )
            said = reply.choices[0].message
            calls = [
                {
                    "name": c.function.name,
                    "args": json.loads(c.function.arguments),
                    "id": c.id,
                }
                for c in said.tool_calls or []
            ]
            message = AIMessage(content=said.content or "", tool_calls=calls)
            return ChatResult(generations=[ChatGeneration(message=message)])

    def run():
        if recovery:
            return framework_recovery.langgraph(Scripted(), recovery, TASK)
        agent = create_react_agent(Real() if real else Scripted(), tools)
        state = agent.invoke({"messages": [("user", TASK)]}, {"recursion_limit": 100})
        return state["messages"][-1].content

    return [LangchainIntegration(), LanggraphIntegration()], run


FRAMEWORKS = {f.__name__: f for f in (openai_agents, pydantic_ai, langgraph)}


def main():
    global world, guarded, real, recovery
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--framework", choices=FRAMEWORKS, required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--guard", action="store_true")
    parser.add_argument("--revive", action="store_true")
    parser.add_argument("--real", action="store_true")
    parser.add_argument("--recovery", choices=framework_recovery.KEYS)
    args = parser.parse_args()
    if args.recovery and (args.guard or args.real):
        parser.error("--recovery runs without --guard and with the scripted model")
    guarded = args.guard
    real = args.run_id if args.real else None
    tools = [run_script, add_changelog]
    if guarded:
        # A note is worded by the model, so the path alone says which action it is.
        tools = [guard.guard(t, identity=("path",)) for t in tools]
    tools = [read_plan, *tools]
    integrations, run = FRAMEWORKS[args.framework](tools)
    sentry_sdk.init(
        dsn=os.environ["SENTRY_DSN"],
        traces_sample_rate=1.0,
        auto_enabling_integrations=False,
        integrations=integrations,
    )
    set_conversation_id(args.run_id)
    coder.EVENTS = coder.path_for(args.run_id, "events")
    world = coder.world_for(
        args.run_id, reply_delay=(0, float(os.environ.get("REPLY_SECONDS", 0)))
    )
    if args.recovery:
        state = coder.path_for(args.run_id, "state")
        recovery = framework_recovery.Recovery(
            args.run_id, state, args.recovery, world.call
        )
    if args.revive and guarded:
        held = os.environ.get("PLUG_SPANS")
        if held:
            spans = json.loads(Path(held).read_text())
        else:
            spans = revive.settled(args.run_id, world.keys)
        if spans is None:
            sys.exit("paused: Sentry never showed an action the shop saw; check by hand")
        guard.recover(spans)
    print(run())


if __name__ == "__main__":
    main()
