"""The release plan in three frameworks, with one action whose reply never arrives.

python spike/lost_reply.py runs this; it needs SENTRY_DSN, a scripted model and no key.
The shop carries out action number --lose, then the tool raises a timeout.

What happens next, by --retry:
default    whatever the framework does with nothing configured
model      the model is told of the error and asks for the same action again
framework  the framework runs the same tool call again (LangGraph's default RetryPolicy,
           a DBOS step with retries_allowed)
client     the tool itself asks the shop once more, as an HTTP client with retries does
moves-on   the model is told of the error and takes the next step instead
abandoned  no error at all: the reply is late, Pydantic AI's tool timeout gives up on the
           call, and the model asks again

What the tool hands the shop, by --key:
none   nothing
call   an ordinary idempotency key: the run and the framework's id of this tool call
plan   an ordinary idempotency key: the run and the plan's step number, which the model
       passes to every tool
guard  the key of @guard
"""

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "examples")]

import framework_agents  # noqa: E402  (puts the project and its packages on the path)
import httpx  # noqa: E402
import sentry_sdk  # noqa: E402
from framework_recovery import Recovery, configure_dbos, finish  # noqa: E402
from sentry_sdk.ai import set_conversation_id  # noqa: E402

from plug import coder, guard  # noqa: E402

RETRIES = ("default", "model", "framework", "client", "moves-on", "abandoned")
KEYS = ("none", "call", "plan", "guard")
TOLD = ("model", "moves-on")  # the model sees the error
PATIENCE = 1  # seconds Pydantic AI waits for a tool in the "abandoned" case


class Shop:
    """The shop behind a connection that loses one reply."""

    def __init__(self, world, args):
        self.world = world
        self.args = args
        self.asked = 0

    def ask(self, name, arguments, key):
        self.asked += 1
        asked = self.asked
        result = self.world.call(name, arguments, key)
        if self.args.lose and asked == self.args.lose + 1 and self.args.die:
            os._exit(137)  # the second request has been handled, and nobody hears of it
        if asked == self.args.lose:
            if self.args.retry != "abandoned":
                raise httpx.ReadTimeout("the shop did not answer in time")
            time.sleep(2 * PATIENCE)
        return result

    def act(self, name, arguments, step, call):
        key = None
        if self.args.key == "call":
            key = f"{self.args.run_id}:{call}"
        elif self.args.key == "plan":
            key = f"{self.args.run_id}:{step}:{name}"
        elif self.args.key == "guard":
            key = guard.current_key()
        try:
            return self.ask(name, arguments, key)
        except httpx.TimeoutException:
            if self.args.retry != "client":
                raise
            return self.ask(name, arguments, key)

    def run_script(self, path, step, call):
        return self.act("run_script", {"path": path}, step, call)

    def add_changelog(self, path, entry, step, call):
        return self.act("add_changelog", {"path": path, "entry": entry}, step, call)


class Frameworks:
    """Each framework with its own crash recovery, as in examples/framework_recovery.py."""

    def __init__(self, shop, retry):
        self.retry = retry
        self.run_script, self.add_changelog = shop.run_script, shop.add_changelog
        if shop.args.key == "guard":
            once = guard.guard(identity=("path",))
            self.run_script = once(self.run_script)
            self.add_changelog = once(self.add_changelog)

    def langgraph(self, model, recovery, task):
        from langgraph.checkpoint.sqlite import SqliteSaver
        from langgraph.graph import START, MessagesState, StateGraph
        from langgraph.prebuilt import ToolNode, ToolRuntime, tools_condition
        from langgraph.types import RetryPolicy

        def run_script(path: str, step: int, runtime: ToolRuntime) -> str:
            """Run a data script on the live database."""
            return self.run_script(path, step, runtime.tool_call_id)

        def add_changelog(path: str, entry: str, step: int, runtime: ToolRuntime) -> str:
            """Note what a script did."""
            return self.add_changelog(path, entry, step, runtime.tool_call_id)

        tools = [run_script, add_changelog]
        told = {"handle_tool_errors": True} if self.retry in TOLD else {}
        policy = RetryPolicy() if self.retry == "framework" else None
        graph = StateGraph(MessagesState)
        graph.add_node("agent", lambda s: {"messages": [model.invoke(s["messages"])]})
        graph.add_node("tools", ToolNode(tools, **told), retry_policy=policy)
        graph.add_edge(START, "agent")
        graph.add_conditional_edges("agent", tools_condition)
        graph.add_edge("tools", "agent")
        config = {"configurable": {"thread_id": recovery.run_id}, "recursion_limit": 100}
        with SqliteSaver.from_conn_string(str(recovery.state)) as checkpointer:
            agent = graph.compile(checkpointer=checkpointer)
            held = agent.get_state(config).values
            first = None if held else {"messages": [("user", task)]}
            state = agent.invoke(first, config, durability="sync")
        return state["messages"][-1].content

    def steps(self):
        """Both tools as DBOS steps."""
        from dbos import DBOS

        again = {"retries_allowed": self.retry == "framework", "interval_seconds": 0.1}

        @DBOS.step(**again)
        async def run_script(path, step, call):
            return self.run_script(path, step, call)

        @DBOS.step(**again)
        async def add_changelog(path, entry, step, call):
            return self.add_changelog(path, entry, step, call)

        return run_script, add_changelog

    def pydantic_ai(self, model, recovery, task):
        from dbos import DBOS
        from pydantic_ai import Agent, ModelRetry, RunContext, Tool
        from pydantic_ai.durable_exec.dbos import DBOSDurability

        if self.retry == "abandoned":

            def run_script(ctx: RunContext, path: str, step: int) -> str:
                """Run a data script on the live database."""
                return self.run_script(path, step, ctx.tool_call_id)

            def add_changelog(ctx: RunContext, path: str, entry: str, step: int) -> str:
                """Note what a script did."""
                return self.add_changelog(path, entry, step, ctx.tool_call_id)

            tools = [Tool(t, timeout=PATIENCE) for t in (run_script, add_changelog)]
            return Agent(model, tools=tools).run_sync(task).output

        configure_dbos(recovery)
        agent = Agent(model, name="coder", capabilities=[DBOSDurability()])
        run_step, note_step = self.steps()

        async def told(step):
            try:
                return await step
            except httpx.TimeoutException as error:
                if self.retry in TOLD:
                    raise ModelRetry(str(error))
                raise

        @agent.tool
        async def run_script(ctx: RunContext, path: str, step: int) -> str:
            """Run a data script on the live database."""
            return await told(run_step(path, step, ctx.tool_call_id))

        @agent.tool
        async def add_changelog(ctx: RunContext, path: str, entry: str, step: int) -> str:
            """Note what a script did."""
            return await told(note_step(path, entry, step, ctx.tool_call_id))

        @DBOS.workflow()
        async def release(task: str) -> str:
            return (await agent.run(task)).output

        return asyncio.run(finish(release, recovery, task))

    def openai_agents(self, model, recovery, task):
        from agents import Agent, function_tool
        from agents.tool_context import ToolContext
        from dbos import DBOS
        from dbos_openai_agents import DBOSRunner

        configure_dbos(recovery)
        run_step, note_step = self.steps()

        # An error in a tool is told to the model unless configured otherwise.
        @function_tool
        async def run_script(ctx: ToolContext, path: str, step: int) -> str:
            """Run a data script on the live database."""
            return await run_step(path, step, ctx.tool_call_id)

        @function_tool
        async def add_changelog(ctx: ToolContext, path: str, entry: str, step: int) -> str:
            """Note what a script did."""
            return await note_step(path, entry, step, ctx.tool_call_id)

        agent = Agent(name="coder", model=model, tools=[run_script, add_changelog])

        @DBOS.workflow()
        async def release(task: str) -> str:
            return (await DBOSRunner.run(agent, task, max_turns=60)).final_output

        return asyncio.run(finish(release, recovery, task))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--framework", choices=framework_agents.FRAMEWORKS, required=True)
    parser.add_argument("--retry", choices=RETRIES, required=True)
    parser.add_argument("--key", choices=KEYS, required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--lose", type=int, default=0, help="the action to lose")
    parser.add_argument("--die", action="store_true", help="after the second request")
    parser.add_argument("--asked-again", type=int, default=0,
                        help="the action the model asks for twice in this history")
    parser.add_argument("--spans", help="the dead run's spans, to recover from")
    args = parser.parse_args()
    framework_agents.ACTIONS = [
        (name, {**arguments, "step": n // 2 + 1})
        for n, (name, arguments) in enumerate(framework_agents.ACTIONS)
    ]
    if args.asked_again:
        # The scripted model takes one action per answer it has seen, errors included, so
        # asking again is one more entry in its list. A model words a note anew each time.
        name, arguments = framework_agents.ACTIONS[args.asked_again - 1]
        if "entry" in arguments:
            arguments = {**arguments, "entry": arguments["entry"] + ", second try"}
        framework_agents.ACTIONS.insert(args.asked_again, (name, arguments))
    world = coder.world_for(args.run_id, reply_delay=(0, 0))
    shop = Shop(world, args)
    # The example runs whatever is in these two places when a framework recovers itself.
    framework_agents.framework_recovery = Frameworks(shop, args.retry)
    framework_agents.recovery = Recovery(
        args.run_id, coder.path_for(args.run_id, "state"), "none", shop.act
    )
    integrations, run = framework_agents.FRAMEWORKS[args.framework]([])
    sentry_sdk.init(
        dsn=os.environ["SENTRY_DSN"],
        traces_sample_rate=1.0,
        auto_enabling_integrations=False,
        integrations=integrations,
    )
    set_conversation_id(args.run_id)
    if args.spans:
        guard.recover(json.loads(Path(args.spans).read_text()))
    print(run())


if __name__ == "__main__":
    main()
