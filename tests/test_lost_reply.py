"""An action lands and its reply is lost: what a retry repeats, by framework and by key.

The expected failures are what @guard gets wrong today; when one is fixed, unittest
reports an unexpected success and the mark comes off.
"""

import asyncio
import gc
import os
import sys
import time
import unittest
import uuid
from importlib.machinery import PathFinder
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "spike"))

import sentry_sdk  # noqa: E402
from sentry_sdk.ai import set_conversation_id  # noqa: E402
from plug import sink  # noqa: E402

from plug import coder, guard  # noqa: E402

LOYALTY_BONUS = 3  # the third action, and the one the plan asks for twice
keys = []


@unittest.skipUnless(
    PathFinder.find_spec("dbos", [*sys.path, str(coder.ROOT / ".deps-frameworks")]),
    "needs requirements-frameworks.txt",
)
class LostReplyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = sink.start()

    def outcome(self, framework, retry, key, death="none"):
        """(actions repeated, actions missing) after one lost reply."""
        import lost_reply

        stamp = f"test-{uuid.uuid4().hex[:8]}"
        self.addCleanup(self.clean, stamp)
        cell = (framework, retry, key, death)
        row = lost_reply.trial(stamp, self.dsn, *cell, LOYALTY_BONUS)
        self.assertEqual(row["exit"], 0, row["error"])
        return row["repeated"], row["missing"]

    def clean(self, stamp):
        gc.collect()  # World leaves its connections open, and Windows locks open files
        for path in (coder.ROOT / "runs").glob(f"lost-{stamp}-*"):
            path.unlink()

    def test_an_ordinary_key_is_enough_when_the_same_call_is_run_again(self):
        for framework in ("openai_agents", "pydantic_ai", "langgraph"):
            with self.subTest(framework):
                self.assertEqual(self.outcome(framework, "framework", "none"), (1, 0))
                self.assertEqual(self.outcome(framework, "framework", "call"), (0, 0))

    def test_an_ordinary_key_is_not_enough_when_the_model_asks_again(self):
        for framework in ("openai_agents", "pydantic_ai", "langgraph"):
            with self.subTest(framework):
                self.assertEqual(self.outcome(framework, "model", "call"), (1, 0))
                self.assertEqual(self.outcome(framework, "model", "guard"), (0, 0))

    def test_a_key_from_the_job_itself_needs_no_trace(self):
        for framework in ("openai_agents", "pydantic_ai", "langgraph"):
            with self.subTest(framework):
                done = self.outcome(framework, "model", "plan", "file lost")
                self.assertEqual(done, (0, 0))

    def test_the_guard_holds_when_the_process_then_dies(self):
        for framework in ("openai_agents", "pydantic_ai", "langgraph"):
            with self.subTest(framework):
                done = self.outcome(framework, "model", "guard", "file lost")
                self.assertEqual(done, (0, 0))


@guard.guard
def slow(order):
    keys.append(guard.current_key())
    time.sleep(1)


@guard.guard
async def quick(order):
    keys.append(guard.current_key())


@guard.guard
def bonus(script, step=None):
    keys.append(guard.current_key())
    if len(keys) == 1:
        raise TimeoutError("the reply was lost")


class GuardGapTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["SENTRY_DSN"] = sink.start()
        coder.init()

    def setUp(self):
        keys.clear()
        sink.SPANS.clear()
        guard.forget()
        set_conversation_id("lost-reply-test")

    def test_a_retry_of_a_call_that_was_given_up_on_reuses_the_key(self):
        async def run():
            # A thread cannot be cancelled: the first call goes on, and never raises.
            # Sentry's integrations open a span for each tool call, as here.
            with self.assertRaises(TimeoutError):
                with sentry_sdk.start_span(name="execute_tool slow"):
                    await asyncio.wait_for(asyncio.to_thread(slow, "7"), 0.7)
            with sentry_sdk.start_span(name="execute_tool slow"):
                await asyncio.to_thread(slow, "7")

        asyncio.run(run())
        self.assertEqual(len(keys), 2)
        self.assertEqual(keys[0], keys[1])

    def test_a_call_cancelled_while_it_is_announced_leaves_no_false_record(self):
        async def run():
            call = asyncio.create_task(quick("7"))
            await asyncio.sleep(0.01)
            call.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await call
            await quick("7")

        asyncio.run(run())
        (used,) = keys
        sentry_sdk.flush(timeout=10)
        guard.recover(sink.stored("lost-reply-test"))
        asyncio.run(quick("7"))
        self.assertEqual(keys[1], used)

    @unittest.expectedFailure
    def test_a_new_action_after_an_unretried_error_gets_a_new_key(self):
        with self.assertRaises(TimeoutError):
            bonus("loyalty_bonus.sql")  # it landed, and the model moves on
        bonus("loyalty_bonus.sql")  # the second one the plan asks for
        self.assertNotEqual(keys[0], keys[1])

    def test_a_step_number_in_the_identity_tells_the_two_actions_apart(self):
        with self.assertRaises(TimeoutError):
            bonus("loyalty_bonus.sql", step=2)
        bonus("loyalty_bonus.sql", step=5)
        self.assertNotEqual(keys[0], keys[1])


if __name__ == "__main__":
    unittest.main()
