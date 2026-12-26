"""The drop-in guard, against the local span receiver."""

import asyncio
import collections
import os
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "spike"))

import sentry_sdk  # noqa: E402
from sentry_sdk.ai import set_conversation_id  # noqa: E402
from plug import sink  # noqa: E402

from plug import coder, guard  # noqa: E402

keys = []


@guard.guard(identity=("customer",))
def send_credit(customer, note):
    keys.append(guard.current_key())


@guard.guard(identity=("card",))
def charge(card):
    keys.append(guard.current_key())


TOOL = {"gen_ai.operation.name": "execute_tool"}
done = collections.Counter()
failures = []


@guard.guard
def flaky(order):
    keys.append(guard.current_key())
    if failures:
        raise TimeoutError(failures.pop())


async def seen(nth, customer):
    return done[customer] >= nth


@guard.guard(happened=seen)
async def post_letter(customer):
    done[customer] += 1
    keys.append(customer)


class Shop:
    @guard.guard
    def refund(self, order, reason=None):
        keys.append(guard.current_key())


@guard.guard(happened=lambda nth, customer: done[customer] >= nth)
def post_parcel(customer):
    done[customer] += 1
    keys.append(customer)


@guard.guard
async def ping(customer):
    keys.append(guard.current_key())


@guard.guard
def slow_credit(customer):
    keys.append(guard.current_key())
    time.sleep(0.5)


@guard.guard(happened=lambda nth, customer: done[customer] >= nth)
def slow_parcel(customer):
    keys.append(customer)
    time.sleep(0.5)
    done[customer] += 1


async def given_up_on(tool, *arguments):
    """A framework's timeout: its span ends, and the thread goes on."""
    with sentry_sdk.start_span(name="execute_tool"):
        call = asyncio.create_task(asyncio.to_thread(tool, *arguments))
        while not keys:
            await asyncio.sleep(0.01)
    return call


async def in_a_span(tool, *arguments):
    with sentry_sdk.start_span(name="execute_tool"):
        await asyncio.to_thread(tool, *arguments)


def stored():
    sentry_sdk.flush(timeout=10)
    return sink.stored("guard-test")  # only what Sentry's API would give back


class GuardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["SENTRY_DSN"] = sink.start()
        coder.init()

    def setUp(self):
        keys.clear()
        sink.SPANS.clear()
        guard.forget()
        done.clear()
        failures.clear()
        sink.REFUSE.clear()
        set_conversation_id("guard-test")

    def test_a_revived_run_gets_the_same_keys_in_the_same_order(self):
        send_credit("ana", "first sale")
        send_credit("ana", "second sale")
        send_credit("ben", "first sale")
        dead = list(keys)
        self.assertEqual(len(set(dead)), 3)  # two credits to one customer stay two
        guard.recover(stored())
        keys.clear()
        send_credit("ana", "worded differently")
        send_credit("ana", "second")
        send_credit("ben", "first sale")
        send_credit("cy", "new work the dead run never reached")
        self.assertEqual(keys[:3], dead)
        self.assertNotIn(keys[3], dead)

    def test_a_revival_reports_the_death_and_links_each_replayed_call(self):
        send_credit("ana", "first sale")
        spans = stored()
        sink.EVENTS.clear()
        sink.SPANS.clear()
        guard.recover(spans)
        send_credit("ana", "first sale")
        sentry_sdk.flush(timeout=10)
        (issue,) = sink.EVENTS
        self.assertEqual(issue["tags"]["dead_trace_id"], spans[-1]["trace"])
        self.assertEqual(issue["tags"]["last_announced_tool"], "send_credit")
        (mark,) = [s for s in sink.SPANS if s["name"].startswith("already announced")]
        (intent,) = [s for s in spans if s.get("gen_ai.operation.name") == "tool_intent"]
        self.assertEqual(mark["links"][0]["span_id"], intent["span_id"])

    def test_a_second_revival_still_has_one_key_per_action(self):
        send_credit("ana", "first sale")
        guard.recover(stored())
        send_credit("ana", "first sale")  # the first revival, which also dies
        guard.recover(stored())
        send_credit("ana", "first sale")
        send_credit("ana", "second sale")
        self.assertEqual(keys[0], keys[2])
        self.assertNotEqual(keys[0], keys[3])

    def test_an_argument_sentry_rewrites_still_gets_its_key_back(self):
        os.environ["PLUG_SECRET"] = "test-secret"
        self.addCleanup(os.environ.pop, "PLUG_SECRET")
        charge("4111111111111111")
        charge("5500005555555559")
        dead = list(keys)
        spans = stored()
        self.assertNotIn("4111111111111111", str(spans))
        guard.recover(spans)
        keys.clear()
        charge("4111111111111111")
        charge("5500005555555559")
        self.assertEqual(keys, dead)

    def test_without_a_secret_a_rewritten_argument_stops_the_revival(self):
        charge("4111111111111111")
        with self.assertRaises(guard.Unmatchable):
            guard.recover(stored())

    def test_a_tool_does_not_run_if_sentry_did_not_get_the_intent(self):
        sink.REFUSE.append(True)
        with self.assertRaises(guard.Unsent):
            send_credit("ana", "first sale")
        self.assertEqual(keys, [])

    def test_a_revival_that_goes_off_course_stops(self):
        send_credit("ana", "first sale")
        guard.recover(stored())
        keys.clear()
        with self.assertRaises(guard.Diverged):
            send_credit("anna", "the model spelled it differently")
        self.assertEqual(keys, [])
        send_credit("ana", "first sale")
        send_credit("anna", "new once the recorded call is accounted for")
        self.assertEqual(len(keys), 2)

    def test_without_keys_an_action_that_happened_is_not_run_again(self):
        post_parcel("ana")
        guard.recover(stored())
        keys.clear()
        post_parcel("ana")
        self.assertEqual(keys, [])

    def test_one_conversation_does_not_take_anothers_keys(self):
        send_credit("ana", "first sale")
        guard.recover(stored())
        set_conversation_id("someone-else")
        send_credit("ana", "first sale")
        self.assertNotEqual(keys[0], keys[1])

    def test_an_async_tool_gets_its_key_back(self):
        asyncio.run(ping("ana"))
        guard.recover(stored())
        asyncio.run(ping("ana"))
        self.assertEqual(keys[0], keys[1])

    def test_a_retry_after_an_error_reuses_the_key(self):
        failures.append("the reply was lost")
        with self.assertRaises(TimeoutError):
            flaky("7")
        flaky("7")
        self.assertEqual(keys[0], keys[1])
        flaky("7")  # a success ends the retrying: this is a new action
        self.assertNotEqual(keys[1], keys[2])

    def test_an_unanswered_call_met_again_after_other_work_stops(self):
        failures.append("the reply was lost")
        with self.assertRaises(TimeoutError):
            flaky("7")
        flaky("8")
        with self.assertRaises(guard.Ambiguous):
            flaky("7")
        self.assertEqual(len(keys), 2)
        first = keys[0]
        guard.recover(stored())  # starting over settles which call is which
        flaky("7")
        flaky("8")
        flaky("7")
        self.assertEqual(keys[2], first)
        self.assertNotIn(keys[4], keys[:4])

    def test_a_retry_beside_a_call_made_before_the_error_reuses_the_key(self):
        failures.append("the reply was lost")
        send_credit("ana", "made first")
        with self.assertRaises(TimeoutError):
            flaky("7")
        flaky("7")
        self.assertEqual(keys[1], keys[2])

    def test_a_call_that_ends_after_it_was_given_up_on_is_still_a_retry(self):
        async def run():
            await (await given_up_on(slow_credit, "ana"))
            await in_a_span(slow_credit, "ana")
            await in_a_span(slow_credit, "ana")

        asyncio.run(run())
        self.assertEqual(keys[0], keys[1])
        self.assertNotEqual(keys[1], keys[2])

    def test_a_result_the_framework_turned_down_is_not_an_answer(self):
        # It gave up in time, but its span ends only after the tool has returned.
        with self.assertRaises(TimeoutError):
            with sentry_sdk.start_span(name="execute_tool", attributes=TOOL):
                send_credit("ana", "sale")
                raise TimeoutError
        for _ in range(2):
            with sentry_sdk.start_span(name="execute_tool", attributes=TOOL):
                send_credit("ana", "sale")
        self.assertEqual(keys[0], keys[1])
        self.assertNotEqual(keys[1], keys[2])

    def test_an_agent_that_fails_later_does_not_undo_an_answer(self):
        with self.assertRaises(TimeoutError):
            with sentry_sdk.start_span(name="invoke_agent"):
                send_credit("ana", "sale")
                raise TimeoutError
        send_credit("ana", "another sale")
        self.assertNotEqual(keys[0], keys[1])

    def test_the_same_call_twice_side_by_side_is_two_actions(self):
        async def run():
            await asyncio.gather(in_a_span(slow_credit, "ana"), in_a_span(slow_credit, "ana"))

        asyncio.run(run())
        self.assertEqual(len(set(keys)), 2)

    def test_side_by_side_without_spans_nothing_tells_a_retry_from_an_action(self):
        first = threading.Thread(target=slow_credit, args=("ana",))
        first.start()
        while not keys:
            time.sleep(0.01)
        with self.assertRaises(guard.Ambiguous):
            slow_credit("ana")
        first.join()

    def test_the_service_is_not_asked_while_the_first_attempt_can_still_act(self):
        async def run():
            call = await given_up_on(slow_parcel, "ana")
            with self.assertRaises(guard.Ambiguous):
                await in_a_span(slow_parcel, "ana")
            await call

        asyncio.run(run())
        self.assertEqual(done["ana"], 1)

    def test_a_missing_intent_stops_the_revival(self):
        for customer in ("ana", "ben", "cy"):
            send_credit(customer, "sale")
        spans = stored()
        del spans[1]
        with self.assertRaises(guard.Incomplete):
            guard.recover(spans)

    def test_happened_is_told_which_occurrence_it_is(self):
        post_parcel("ana")
        post_parcel("ana")
        done["ana"] = 1  # the second was announced but never arrived
        guard.recover(stored())
        keys.clear()
        post_parcel("ana")
        post_parcel("ana")
        self.assertEqual(keys, ["ana"])

    def test_an_async_happened_is_awaited(self):
        asyncio.run(post_letter("ana"))
        done["ana"] = 0
        guard.recover(stored())
        keys.clear()
        asyncio.run(post_letter("ana"))
        self.assertEqual(keys, ["ana"])

    def test_a_stop_is_not_swallowed_by_except_exception(self):
        self.assertFalse(issubclass(guard.Stop, Exception))

    def test_mistakes_are_refused_when_decorating(self):
        with self.assertRaises(ValueError):
            guard.guard(identity=("customer_id",))(lambda customer: None)
        with self.assertRaises(TypeError):
            guard.guard(happened=seen)(lambda customer: None)

    def test_no_conversation_id_means_no_run(self):
        set_conversation_id(None)
        with self.assertRaises(guard.Unsent):
            send_credit("ana", "sale")
        self.assertEqual(keys, [])

    def test_self_and_defaults_do_not_change_the_identity(self):
        Shop().refund("7")
        guard.recover(stored())
        Shop().refund("7", reason=None)
        self.assertEqual(keys[0], keys[1])

    def test_an_argument_without_stable_text_is_refused(self):
        with self.assertRaises(guard.Unmatchable):
            send_credit(object(), "sale")
        self.assertEqual(keys, [])


if __name__ == "__main__":
    unittest.main()
