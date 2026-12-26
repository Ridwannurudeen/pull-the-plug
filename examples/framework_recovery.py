"""Each framework's own crash recovery, set up as its documentation says, for comparison.

python examples/framework_agents.py --framework langgraph --run-id demo-1 --recovery call

Run the same command again after a kill and it resumes from its local state file.
LangGraph: a SQLite checkpointer, resumed on the same thread.
https://docs.langchain.com/oss/python/langgraph/checkpointers
Pydantic AI and the OpenAI Agents SDK: DBOS workflows with SQLite, tools as steps.
https://pydantic.dev/docs/ai/integrations/durable_execution/dbos/
https://docs.dbos.dev/integrations/openai-agents

The key a tool hands the service, by --recovery:
none   no key: what these setups do unless the tool's author adds one
call   the run and the framework's id of this tool call
step   the run and the position of this step in it
"""

import asyncio
import dataclasses
from pathlib import Path
from typing import Callable

KEYS = ("none", "call", "step")


@dataclasses.dataclass(frozen=True)
class Recovery:
    run_id: str
    state: Path  # the framework's own SQLite file
    key: str  # one of KEYS
    act: Callable  # act(tool name, arguments, idempotency key or None)

    def do(self, name, arguments, **keys):
        return self.act(name, arguments, keys.get(self.key))


def langgraph(model, recovery, task):
    from langgraph.checkpoint.sqlite import SqliteSaver
    from langgraph.prebuilt import ToolRuntime, create_react_agent

    def do(name, arguments, runtime):
        thread = runtime.config["configurable"]["thread_id"]
        step = runtime.config["metadata"]["langgraph_step"]
        return recovery.do(
            name,
            arguments,
            call=f"{thread}:{runtime.tool_call_id}",
            step=f"{thread}:{step}",
        )

    def run_script(path: str, runtime: ToolRuntime) -> str:
        """Run a data script on the live database."""
        return do("run_script", {"path": path}, runtime)

    def add_changelog(path: str, entry: str, runtime: ToolRuntime) -> str:
        """Note what a script did."""
        return do("add_changelog", {"path": path, "entry": entry}, runtime)

    config = {"configurable": {"thread_id": recovery.run_id}, "recursion_limit": 100}
    with SqliteSaver.from_conn_string(str(recovery.state)) as checkpointer:
        tools = [run_script, add_changelog]
        agent = create_react_agent(model, tools, checkpointer=checkpointer)
        # No input means: go on from the last checkpoint of this thread.
        held = agent.get_state(config).values
        first = None if held else {"messages": [("user", task)]}
        # The documentation asks for "sync" where a side effect's key is in the state.
        state = agent.invoke(first, config, durability="sync")
    return state["messages"][-1].content


def configure_dbos(recovery):
    from dbos import DBOS

    DBOS(
        config={
            "name": "release-plan",
            "system_database_url": f"sqlite:///{recovery.state.as_posix()}",
        }
    )


async def finish(workflow, recovery, task):
    """Start the workflow, or wait for the one that launching DBOS has just recovered."""
    from dbos import DBOS, SetWorkflowID

    DBOS.launch()
    if await DBOS.get_workflow_status_async(recovery.run_id):
        handle = await DBOS.retrieve_workflow_async(recovery.run_id)
        return await handle.get_result()
    with SetWorkflowID(recovery.run_id):
        return await workflow(task)


def pydantic_ai(model, recovery, task):
    from dbos import DBOS
    from pydantic_ai import Agent, RunContext
    from pydantic_ai.durable_exec.dbos import DBOSDurability

    configure_dbos(recovery)
    agent = Agent(model, name="coder", capabilities=[DBOSDurability()])

    @DBOS.step()
    async def act(name, arguments, call):
        step = f"{DBOS.workflow_id}:{DBOS.step_id}"
        return recovery.do(name, arguments, call=call, step=step)

    def call_key(ctx):
        return f"{DBOS.workflow_id}:{ctx.run_step}:{ctx.tool_call_id}"

    @agent.tool
    async def run_script(ctx: RunContext, path: str) -> str:
        """Run a data script on the live database."""
        return await act("run_script", {"path": path}, call_key(ctx))

    @agent.tool
    async def add_changelog(ctx: RunContext, path: str, entry: str) -> str:
        """Note what a script did."""
        arguments = {"path": path, "entry": entry}
        return await act("add_changelog", arguments, call_key(ctx))

    @DBOS.workflow()
    async def release(task: str) -> str:
        return (await agent.run(task)).output

    return asyncio.run(finish(release, recovery, task))


def openai_agents(model, recovery, task):
    from agents import Agent, function_tool
    from agents.tool_context import ToolContext
    from dbos import DBOS
    from dbos_openai_agents import DBOSRunner

    configure_dbos(recovery)

    def do(name, arguments, ctx):
        return recovery.do(
            name,
            arguments,
            call=f"{DBOS.workflow_id}:{ctx.tool_call_id}",
            step=f"{DBOS.workflow_id}:{DBOS.step_id}",
        )

    @function_tool
    @DBOS.step()
    async def run_script(ctx: ToolContext, path: str) -> str:
        """Run a data script on the live database."""
        return do("run_script", {"path": path}, ctx)

    @function_tool
    @DBOS.step()
    async def add_changelog(ctx: ToolContext, path: str, entry: str) -> str:
        """Note what a script did."""
        return do("add_changelog", {"path": path, "entry": entry}, ctx)

    agent = Agent(name="coder", model=model, tools=[run_script, add_changelog])

    @DBOS.workflow()
    async def release(task: str) -> str:
        return (await DBOSRunner.run(agent, task, max_turns=60)).final_output

    return asyncio.run(finish(release, recovery, task))
