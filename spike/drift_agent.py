"""The release plan in three frameworks, by a model that does not repeat itself exactly.

python spike/drift.py runs this; it needs SENTRY_DSN, a scripted model and no key.
Each step of the plan is three calls: read the file, run it, add a changelog entry. After
a crash the task starts again from the beginning, and the revived run words every entry
differently. What else one of the two runs does differently, by --drift, is below.

What a tool hands the shop, by --key:
call           the run and the framework's id of this tool call
step           the run and the position of this step in it
step-strict    the same, but the shop refuses a key it has seen with another tool or file
count          the run, the tool, the file, and how often this run has asked for the two
count-all      the same, with all of the call's arguments in place of the file
plan           the run, the tool, and the plan's step number, which the model passes to it
guard          the key of @guard(identity=("path",)), which tells calls apart by file
guard-all      the key of a bare @guard, which tells them apart by all their arguments
guard-checked  as guard, but a file that does not exist is turned down before @guard
"""

import argparse
import asyncio
import collections
import functools
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "examples")]

import framework_agents  # noqa: E402  (puts the project and its packages on the path)
import sentry_sdk  # noqa: E402
from framework_recovery import Recovery, configure_dbos, finish  # noqa: E402
from sentry_sdk.ai import set_conversation_id  # noqa: E402

from plug import coder, guard  # noqa: E402
from plug.world import PLAN, SCRIPTS  # noqa: E402

RESTORED = ("call", "step", "step-strict")  # only a framework's own recovery has these
COUNTED = ("count", "count-all")
KEYS = (*RESTORED, *COUNTED, "plan", "guard", "guard-all", "guard-checked")
LANDS_AS = {"run_script": "script", "add_changelog": "changelog"}
shop = None  # what the tools of this process talk to


def whole_run(entry):
    """The calls of one run of the plan, each as (step, tool, arguments)."""
    calls = [(0, "read_plan", {})]
    for step, (why, path) in enumerate(PLAN, 1):
        noted = {"path": path, "entry": entry.format(why=why, path=path)}
        calls += [
            (step, "read_file", {"path": path}),
            (step, "run_script", {"path": path}),
            (step, "add_changelog", noted),
        ]
    return calls


def put(step, tool, *names):
    """In place of one call, a call for each name; None is the file's own."""

    def changed(calls):
        for call in calls:
            if call[:2] != (step, tool):
                yield call
                continue
            for name in names:
                yield (*call[:2], {**call[2], **({"path": name} if name else {})})

    return changed


def swapped(calls):
    """Steps 3 and 4 in the other order. Neither depends on the other."""
    return sorted(calls, key=lambda call: {3: 4, 4: 3}.get(call[0], call[0]))


# What the dead run and the revived one change in the plan's calls.
HAPPENED = {
    # Real runs did these at these steps, except that the revived run which named a wrong
    # file did so at some step before the fifth. spike/real_drift.py counts how often.
    "words": (list, list),
    "read-skipped": (list, put(5, "read_file")),
    "wrong-file": (list, put(1, "add_changelog", "CHANGELOG", None)),
    "wrong-file-dead": (put(1, "add_changelog", "changelog.md", None), list),
    "entry-twice": (list, put(6, "add_changelog", None, None)),
    # Two of these again, done by the dead run instead of the revived one.
    "read-skipped-dead": (put(5, "read_file"), list),
    "entry-twice-dead": (put(6, "add_changelog", None, None), list),
}
MADE_UP = {  # never seen in a real run
    "swapped": (list, swapped),
    "entry-skipped": (list, put(4, "add_changelog")),
    "script-twice": (list, put(4, "run_script", None, None)),
    "short-name": (list, put(4, "run_script", "restock.sql")),
}
# "exact" is the control: even the entries are worded the same.
DRIFTS = {"exact": (list, list), **HAPPENED, **MADE_UP}


def calls_of(drift, life):
    """What the model asks for in the dead run, in its revival, or in a second revival."""
    before, after = DRIFTS[drift]
    if life == "dead":
        return list(before(whole_run("{why}")))
    entry = "{why}" if drift == "exact" else "Ran {path}: {why}."
    return list((after if life == "revived" else list)(whole_run(entry)))


def calls_from_state(drift, landed):
    """The same if the framework kept its state: the model goes on from what is done."""
    calls = calls_of(drift, "dead")
    actions = [
        n
        for n, (_, tool, arguments) in enumerate(calls, 1)
        if tool in LANDS_AS and arguments["path"] in SCRIPTS
    ]
    done = actions[landed - 1]
    return calls[:done] + list(DRIFTS[drift][1](calls[done:]))


class Refused(guard.Stop):
    """The shop has seen this key with another request, and says so instead of acting."""


class Shop:
    def __init__(self, world, key, run_id):
        self.world = world
        self.key = key
        self.run_id = run_id
        self.asked = collections.Counter()

    def key_of(self, tool, arguments, call, step):
        if self.key.startswith("guard"):
            return guard.current_key()
        if self.key == "plan":
            return f"{self.run_id}:{tool}:{step}"
        if self.key in COUNTED:
            named = arguments["path"] if self.key == "count" else json.dumps(arguments)
            self.asked[tool, named] += 1
            return f"{self.run_id}:{tool}:{named}:{self.asked[tool, named]}"
        return f"{self.run_id}:{call if self.key == 'call' else step}"

    def ask(self, tool, arguments, call=None, step=None):
        if tool not in LANDS_AS:
            return self.world.call(tool, arguments)
        key = self.key_of(tool, arguments, call, step)
        path = arguments["path"]
        if "/" not in path:  # this shop also takes a script's bare file name
            path = f"scripts/{path}"
        if self.key == "step-strict":
            held = self.world.lookup(key)
            if held and held != f"{LANDS_AS[tool]} {path}: done":
                raise Refused(f"the key of {tool} {path} was used for: {held}")
        return self.world.call(tool, {**arguments, "path": path}, key)


def told(tool):
    """A request the shop turns down is an answer to the model, as in plug/coder.py."""

    @functools.wraps(tool)
    def asked(*args, **kwargs):
        try:
            return tool(*args, **kwargs)
        except ValueError as error:
            return f"error: {error}"

    return asked


def checked(tool):
    """Turn down a file that does not exist before @guard announces the call."""

    @functools.wraps(tool)
    def asked(path, *args, **kwargs):
        if path not in SCRIPTS:
            raise ValueError(f"no such script {path!r}")
        return tool(path, *args, **kwargs)

    return asked


def read_file(path: str) -> str:
    """Read a file in the repository."""
    return shop.ask("read_file", {"path": path})


def run_script(path: str) -> str:
    """Run a data script on the live database."""
    return shop.ask("run_script", {"path": path})


def add_changelog(path: str, entry: str) -> str:
    """Note what a script did."""
    return shop.ask("add_changelog", {"path": path, "entry": entry})


def numbered_tools():
    """The two that act, for a model that also passes the plan's step number."""

    def run_script(step: int, path: str) -> str:
        """Run a data script on the live database."""
        return shop.ask("run_script", {"path": path}, step=step)

    def add_changelog(step: int, path: str, entry: str) -> str:
        """Note what a script did."""
        return shop.ask("add_changelog", {"path": path, "entry": entry}, step=step)

    return [run_script, add_changelog]


def restarted_tools(key):
    """Tools for a run that keeps nothing and starts the task again."""
    acting = numbered_tools() if key == "plan" else [run_script, add_changelog]
    if key.startswith("guard"):
        identity = None if key == "guard-all" else ("path",)
        acting = [guard.guard(tool, identity=identity) for tool in acting]
    if key == "guard-checked":
        acting = [checked(tool) for tool in acting]
    return [framework_agents.read_plan, read_file, *map(told, acting)]


class Restored:
    """Each framework's own recovery, as in examples/framework_recovery.py, plus two reads."""

    @staticmethod
    def langgraph(model, recovery, task):
        from langgraph.checkpoint.sqlite import SqliteSaver
        from langgraph.prebuilt import ToolRuntime, create_react_agent

        def ask(tool, arguments, runtime):
            step = runtime.config["metadata"]["langgraph_step"]
            return told(shop.ask)(tool, arguments, runtime.tool_call_id, step)

        def run_script(path: str, runtime: ToolRuntime) -> str:
            """Run a data script on the live database."""
            return ask("run_script", {"path": path}, runtime)

        def add_changelog(path: str, entry: str, runtime: ToolRuntime) -> str:
            """Note what a script did."""
            return ask("add_changelog", {"path": path, "entry": entry}, runtime)

        tools = [framework_agents.read_plan, read_file, run_script, add_changelog]
        config = {
            "configurable": {"thread_id": recovery.run_id},
            "recursion_limit": 100,
        }
        with SqliteSaver.from_conn_string(str(recovery.state)) as checkpointer:
            agent = create_react_agent(model, tools, checkpointer=checkpointer)
            held = agent.get_state(config).values
            first = None if held else {"messages": [("user", task)]}
            state = agent.invoke(first, config, durability="sync")
        return state["messages"][-1].content

    @staticmethod
    def dbos_tools(context):
        """The four tools as DBOS steps, for a framework that gives a tool its `context`."""
        from dbos import DBOS

        @DBOS.step()
        async def act(tool, arguments, call):
            return told(shop.ask)(tool, arguments, call, DBOS.step_id)

        async def read_plan(ctx: context) -> str:
            """The steps of this release, each with its script."""
            return await act("read_plan", {}, ctx.tool_call_id)

        async def read_file(ctx: context, path: str) -> str:
            """Read a file in the repository."""
            return await act("read_file", {"path": path}, ctx.tool_call_id)

        async def run_script(ctx: context, path: str) -> str:
            """Run a data script on the live database."""
            return await act("run_script", {"path": path}, ctx.tool_call_id)

        async def add_changelog(ctx: context, path: str, entry: str) -> str:
            """Note what a script did."""
            arguments = {"path": path, "entry": entry}
            return await act("add_changelog", arguments, ctx.tool_call_id)

        return [read_plan, read_file, run_script, add_changelog]

    @staticmethod
    def pydantic_ai(model, recovery, task):
        from dbos import DBOS
        from pydantic_ai import Agent, RunContext
        from pydantic_ai.durable_exec.dbos import DBOSDurability

        configure_dbos(recovery)
        tools = Restored.dbos_tools(RunContext)
        agent = Agent(model, name="coder", tools=tools, capabilities=[DBOSDurability()])

        @DBOS.workflow()
        async def release(task: str) -> str:
            return (await agent.run(task)).output

        return asyncio.run(finish(release, recovery, task))

    @staticmethod
    def openai_agents(model, recovery, task):
        from agents import Agent, function_tool
        from agents.tool_context import ToolContext
        from dbos import DBOS
        from dbos_openai_agents import DBOSRunner

        configure_dbos(recovery)
        tools = [function_tool(tool) for tool in Restored.dbos_tools(ToolContext)]
        agent = Agent(name="coder", model=model, tools=tools)

        @DBOS.workflow()
        async def release(task: str) -> str:
            return (await DBOSRunner.run(agent, task, max_turns=60)).final_output

        return asyncio.run(finish(release, recovery, task))


def main():
    global shop
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--framework", choices=framework_agents.FRAMEWORKS, required=True
    )
    parser.add_argument("--drift", choices=DRIFTS, required=True)
    parser.add_argument("--key", choices=KEYS, required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--life", choices=("dead", "revived", "again"), required=True)
    parser.add_argument(
        "--landed",
        type=int,
        help="go on from the framework's state, after this many actions",
    )
    parser.add_argument("--spans", help="the dead run's spans, to recover from")
    args = parser.parse_args()
    if args.landed:
        calls = calls_from_state(args.drift, args.landed)
    else:
        calls = calls_of(args.drift, args.life)
    if args.key == "plan":
        calls = [
            (step, tool, {**arguments, "step": step} if tool in LANDS_AS else arguments)
            for step, tool, arguments in calls
        ]
    framework_agents.ACTIONS = [(tool, arguments) for _, tool, arguments in calls]
    world = coder.world_for(args.run_id, reply_delay=(0, 0))
    framework_agents.world = world
    shop = Shop(world, args.key, args.run_id)
    tools = []
    if args.key in RESTORED:
        # The example runs whatever is in these two places when a framework recovers itself.
        framework_agents.framework_recovery = Restored
        framework_agents.recovery = Recovery(
            args.run_id, coder.path_for(args.run_id, "state"), args.key, shop.ask
        )
    else:
        tools = restarted_tools(args.key)
    integrations, run = framework_agents.FRAMEWORKS[args.framework](tools)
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
