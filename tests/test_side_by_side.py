"""Tools called at once in one turn: which span is whose, in the guard and in frameworks."""

import asyncio
import json
import os
import subprocess
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from importlib.machinery import PathFinder

import sentry_sdk
from sentry_sdk.ai import set_conversation_id

from plug import coder, guard, sink

keys = []
slow = {}  # customer: what the service waits for before it answers
failing = []  # non-empty: the next request lands and its reply is lost


@guard.guard
def remit(customer):
    keys.append(guard.current_key())
    if failing:
        raise TimeoutError(failing.pop())
    if customer in slow:
        slow.pop(customer).wait(5)


async def opened(name):
    """The span of a tool call, opened as a framework's hook does: in a task of its own,
    on the scope all calls of the turn share."""

    async def hook():
        attributes = {"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": name}
        return sentry_sdk.start_span(name=f"execute_tool {name}", attributes=attributes)

    return await asyncio.create_task(hook())


async def called(name="remit", customer="ana"):
    """One call alone in its turn."""
    span = await opened(name)
    try:
        await asyncio.to_thread(remit, customer)
    finally:
        span.end()


class OwnSpanTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["SENTRY_DSN"] = sink.start()
        coder.init()

    def setUp(self):
        for each in (keys, slow, failing):
            each.clear()
        guard.forget()

    async def asyncSetUp(self):
        set_conversation_id("side-by-side-test")

    async def given_up_on(self, own, *beside):
        """remit(ana) answers only after the framework has ended its span."""
        slow["ana"] = answer = threading.Event()
        call = asyncio.create_task(asyncio.to_thread(remit, "ana"))
        while not keys:
            await asyncio.sleep(0.01)
        own.end()
        answer.set()
        await call
        for span in beside:
            span.end()

    async def test_a_sibling_that_fails_does_not_undo_an_answer(self):
        own, sibling = await opened("remit"), await opened("mail")
        await asyncio.to_thread(remit, "ana")
        own.end()
        sibling.status = "error"
        sibling.end()
        await called()  # a second one, wanted
        self.assertEqual(len(set(keys)), 2)

    async def test_a_sibling_that_is_fine_does_not_hide_a_timeout(self):
        own, sibling = await opened("remit"), await opened("mail")
        await self.given_up_on(own, sibling)
        await called()  # the retry
        self.assertEqual((len(keys), len(set(keys))), (2, 1))

    async def test_a_span_that_fell_off_the_scope_is_still_found(self):
        look, own = await opened("look"), await opened("remit")
        look.end()  # the scope goes back to what it held before both
        self.assertIsNot(sentry_sdk.get_current_span(), own)
        await self.given_up_on(own)
        await called()
        self.assertEqual((len(keys), len(set(keys))), (2, 1))

    async def test_the_same_call_twice_in_one_turn_is_two_actions(self):
        spans = [await opened("remit"), await opened("remit")]
        slow["ana"] = answer = threading.Event()
        first = asyncio.create_task(asyncio.to_thread(remit, "ana"))
        while not keys:
            await asyncio.sleep(0.01)
        await asyncio.to_thread(remit, "ana")
        answer.set()
        await first
        for span in spans:
            span.end()
        await called()
        self.assertEqual(len(set(keys)), 3)

    async def test_two_calls_of_one_tool_that_do_not_agree_stop_a_like_call(self):
        """Either span could be ana's: hers was answered, or it was not."""
        spans = [await opened("remit"), await opened("remit")]
        await asyncio.to_thread(remit, "ana")
        failing.append("the reply was lost")
        with self.assertRaises(TimeoutError):
            await asyncio.to_thread(remit, "ben")
        spans[0].end()
        spans[1].status = "error"
        spans[1].end()
        with self.assertRaisesRegex(guard.Ambiguous, "beside others"):
            await called()
        self.assertEqual(len(keys), 2)
        await called(customer="ben")  # that one raised, so this is its retry
        self.assertEqual(keys[1], keys[2])

    async def test_a_tool_the_framework_knows_by_another_name(self):
        own = await opened("send_money")
        await self.given_up_on(own)
        await called("send_money")
        self.assertEqual(len(set(keys)), 1)
        await called("send_money")
        self.assertEqual(len(set(keys)), 2)
        # Beside another tool nothing tells the two spans apart.
        keys.clear()
        guard.forget()
        own, sibling = await opened("send_money"), await opened("mail")
        await self.given_up_on(own, sibling)
        with self.assertRaisesRegex(guard.Ambiguous, "beside others"):
            await called("send_money")

    async def test_agents_with_ids_of_their_own_do_not_meet(self):
        async def agent(customer):
            with sentry_sdk.new_scope():
                set_conversation_id(f"side-by-side-{customer}")
                await called(customer=customer)
                await called(customer=customer)

        await asyncio.gather(agent("ana"), agent("ben"))
        self.assertEqual(len(set(keys)), 4)


FOUND = PathFinder.find_spec("langgraph", [*sys.path, str(coder.ROOT / ".deps-frameworks")])


@unittest.skipUnless(FOUND, "needs requirements-frameworks.txt")
class FrameworksTest(unittest.TestCase):
    """spike/side_by_side_agent.py says what each scenario does."""

    def check(self, scenario, refunds, frameworks=("openai_agents", "pydantic_ai", "langgraph")):
        cells = [(f, kind) for f in frameworks for kind in ("sync", "async")]
        with ThreadPoolExecutor() as pool:
            ends = list(pool.map(lambda cell: self.run_agent(*cell, scenario), cells))
        for cell, (end, did) in zip(cells, ends):
            with self.subTest(cell):
                self.assertIn((end, did.count("refund ana")), refunds)

    def run_agent(self, framework, kind, scenario):
        script = coder.ROOT / "spike" / "side_by_side_agent.py"
        job = ["--framework", framework, "--kind", kind, "--scenario", scenario]
        ran = subprocess.run(
            [sys.executable, str(script), *job], capture_output=True, text=True, timeout=300
        )
        self.assertEqual(ran.returncode, 0, ran.stderr[-1500:])
        said = json.loads(ran.stdout.splitlines()[-1])
        return said["end"], said["did"]

    def test_a_sibling_that_fails_does_not_undo_an_answer(self):
        self.check("fails", [("end", 2)])

    def test_the_same_call_twice_in_one_turn_and_once_more(self):
        # Which of two like spans is whose cannot always be told: then the third call stops.
        self.check("twice", [("end", 3), ("Ambiguous", 2)])

    def test_a_timeout_beside_a_tool_that_is_fine(self):
        # LangGraph has no timeout for one tool.
        self.check("late", [("end", 1)], ("openai_agents", "pydantic_ai"))

    def test_a_timeout_beside_a_tool_that_is_done_at_once(self):
        self.check("quick", [("end", 1)], ("openai_agents", "pydantic_ai"))

    def test_one_of_two_like_calls_fails(self):
        self.check("both", [("end", 2), ("Ambiguous", 1)])


if __name__ == "__main__":
    unittest.main()
