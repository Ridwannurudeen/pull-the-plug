"""The key names the action: what it is made from, and what a record says about it."""

import os
import unittest
import uuid
from unittest import mock

import sentry_sdk
from sentry_sdk.ai import set_conversation_id

from plug import coder, guard, revive, sink

RUN = "names-test"
log = []  # (key, action) in the order the service did them
shipped = []  # what the service without keys did


def held():
    return [key for key, _ in log]


def actions():
    return [action for _, action in log]


@guard.guard(identity=("customer",))
def award(customer, note=""):
    if guard.current_key() not in held():
        log.append((guard.current_key(), customer))
    return "done"


@guard.guard
def bill(card):
    if guard.current_key() not in held():
        log.append((guard.current_key(), card))
    return "done"


@guard.guard(happened=lambda nth, customer: shipped.count(customer) >= nth)
def mail(customer):
    shipped.append(customer)


def read_back():
    sentry_sdk.flush(timeout=10)
    return sink.stored(RUN)


def intents(spans):
    return [s for s in spans if s.get("gen_ai.operation.name") == "tool_intent"]


class NamesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["SENTRY_DSN"] = sink.start()
        coder.init()

    def setUp(self):
        for each in (log, shipped, sink.SPANS, sink.EVENTS):
            each.clear()
        self.new_process()

    def new_process(self, spans=None):
        guard.forget()
        set_conversation_id(RUN)
        if spans is not None:
            guard.recover(spans)

    def settled(self, spans, needs):
        with mock.patch.object(revive, "fetch", lambda _: spans):
            return revive.settled(RUN, needs, quiet=0.02, timeout=0.5, pause=0.03)

    def test_the_key_is_pinned(self):
        """A change to how the key is made would double every action of a running job."""
        made = guard._action("job-1", "send_credit", '{"customer": "ana"}', 1)
        self.assertEqual(made, "accbdjidboogglbdgofgbcmdblglhgfk")

    def test_a_clean_process_makes_the_same_keys_with_nothing_read(self):
        award("ana")
        award("ana")
        award("ben")
        first = held()
        self.assertEqual(len(set(first)), 3)  # two credits to one customer stay two
        log.clear()
        self.new_process()
        award("ana", note="worded differently")
        award("ana")
        award("ben")
        self.assertEqual(held(), first)

    def test_the_key_is_the_same_whatever_the_secret(self):
        award("ana")
        with mock.patch.dict(os.environ, PLUG_SECRET="one"):
            self.new_process()
            award("ana")
        with mock.patch.dict(os.environ, PLUG_SECRET="another"):
            self.new_process()
            award("ana")
        self.assertEqual(actions(), ["ana"])

    def test_another_conversation_has_other_keys(self):
        award("ana")
        guard.forget()
        set_conversation_id(RUN + "-2")
        award("ana")
        self.assertEqual(actions(), ["ana", "ana"])

    def test_needs_is_met_by_the_key_an_intent_stands_for(self):
        award("ana")
        award("ben")
        spans = read_back()
        self.assertEqual(guard.unannounced(held(), spans), set())
        without = [s for s in spans if s is not intents(spans)[-1]]
        self.assertEqual(guard.unannounced(held(), without), {held()[-1]})
        self.assertIsNone(self.settled(without, held))
        self.assertEqual(self.settled(spans, held), spans)

    def test_needs_is_met_by_the_fingerprint_when_sentry_rewrote_the_arguments(self):
        with mock.patch.dict(os.environ, PLUG_SECRET="test-secret"):
            bill("4242424242424242")
            spans = read_back()
            (intent,) = intents(spans)
            self.assertIn("[creditcard]", intent["gen_ai.tool.call.arguments"])
            self.assertNotIn(held()[0], str(spans))  # the key itself is not in Sentry
            self.assertEqual(guard.unannounced(held(), spans), set())
            self.assertEqual(
                guard.unannounced(["some other key"], spans), {"some other key"}
            )
            self.new_process(self.settled(spans, held))
            bill("4242424242424242")
        self.assertEqual(actions(), ["4242424242424242"])
        # Without the secret nobody can tie the key to the intent, however long they wait.
        with self.assertRaisesRegex(guard.Unmatchable, "PLUG_SECRET"):
            guard.unannounced(held(), spans)

    def test_needs_waits_for_the_first_of_two_like_calls(self):
        award("ana")
        with mock.patch.object(guard, "_key") as unreachable:
            unreachable.set.side_effect = KeyboardInterrupt  # dies before it acts
            with self.assertRaises(KeyboardInterrupt):
                award("ana")
        spans = read_back()
        late = next(s for s in intents(spans) if s["span.name"] == "tool_intent award 1")
        behind = [s for s in spans if s is not late]
        # The second intent says there was a first: its own key is not known without it.
        self.assertEqual(guard.unannounced(held(), behind), set(held()))
        self.assertIsNone(self.settled(behind, held))
        self.new_process(self.settled(spans, held))
        award("ana")
        award("ana")
        self.assertEqual(actions(), ["ana", "ana"])

    def test_waiting_ends_when_no_intent_can_tell_the_key(self):
        """Three records recover() turns down with a reason, which it must get to say."""
        bill("4242424242424242")
        spans = read_back()
        with self.assertRaisesRegex(guard.Unmatchable, "Sentry rewrote"):
            guard.recover(self.settled(spans, held))

        self.setUp()
        with mock.patch.dict(os.environ, PLUG_SECRET="one"):
            award("ana")
        spans = read_back()
        for secret in ({}, {"PLUG_SECRET": "another"}):
            with mock.patch.dict(os.environ, secret):
                with self.assertRaisesRegex(guard.Unmatchable, "set PLUG_SECRET"):
                    guard.recover(self.settled(spans, held))

        self.setUp()
        award("ana")
        self.new_process()
        award("ben")  # another call as the same step, and both landed
        self.assertEqual(actions(), ["ana", "ben"])
        with self.assertRaisesRegex(guard.Incomplete, r"without recover\(\)"):
            guard.recover(self.settled(read_back(), held))

    def test_a_job_after_a_recovered_one_is_not_marked_as_revived(self):
        award("ana")
        self.new_process(read_back())
        award("ana")
        set_conversation_id(RUN + "-next")
        award("ana")
        sentry_sdk.flush(timeout=10)
        (intent,) = intents(sink.stored(RUN + "-next"))
        self.assertEqual(intent["span.name"], "tool_intent award 1")

    def test_a_conversation_id_that_is_not_text_is_refused(self):
        for other in (4711, uuid.uuid4()):
            set_conversation_id(other)
            with self.assertRaisesRegex(guard.Unsent, "text"):
                award("ana")
            with self.assertRaisesRegex(guard.Unsent, "text"):
                guard.recover([])
        self.assertEqual(actions(), [])

    def test_the_key_asked_for_outside_the_tool_says_so(self):
        for ask in (guard.current_key, guard.seen_before):
            with self.assertRaisesRegex(LookupError, "inside a guarded tool"):
                ask()

    def test_an_intent_of_plug_coder_stands_for_its_own_id(self):
        spans = [{"span_id": "abc", "span.name": "tool_intent run_script"}]
        self.assertEqual(guard.unannounced(["abc", "other"], spans), {"other"})

    def test_a_step_announced_twice_by_a_counting_tool_still_stops(self):
        """A service that only counts may hold two of what two processes each announced."""
        with mock.patch.object(guard, "_key") as unreachable:
            unreachable.set.side_effect = KeyboardInterrupt  # dies before it acts
            with self.assertRaises(KeyboardInterrupt):
                mail("ana")
        spans = read_back()
        self.new_process([s for s in spans if s not in intents(spans)])
        mail("ana")  # the intent was unreadable, and the service held nothing
        self.assertEqual(shipped, ["ana"])
        self.new_process(read_back())  # a third life sees both intents of that step
        with self.assertRaisesRegex(guard.Incomplete, "may have done it twice"):
            mail("ana")
        self.assertEqual(shipped, ["ana"])

    def test_a_first_step_announced_again_by_a_revival_is_one_action(self):
        with mock.patch.object(guard, "_key") as unreachable:
            unreachable.set.side_effect = KeyboardInterrupt  # dies before it acts
            with self.assertRaises(KeyboardInterrupt):
                award("ana")
        spans = read_back()
        self.new_process([s for s in spans if s not in intents(spans)])
        award("ana")  # Sentry showed no intent at all, so this is step 1 again
        names = [s["span.name"] for s in intents(read_back())]
        self.assertEqual(sorted(names), ["tool_intent award 1", "tool_intent award 1 revived"])
        self.new_process(read_back())  # a third life sees both
        award("ana")
        award("ben")
        self.assertEqual(actions(), ["ana", "ben"])

    def test_two_that_started_from_nothing_stop_a_revival_even_with_the_same_call(self):
        award("ana")
        self.new_process()  # a second job on the same id, or the same job started twice
        award("ana")
        self.assertEqual(actions(), ["ana"])  # one key: the second was taken for done
        with self.assertRaisesRegex(guard.Incomplete, "from nothing"):
            self.new_process(read_back())

    def test_two_different_calls_as_one_step_still_stop(self):
        award("ana")
        self.new_process()
        award("ben")
        with self.assertRaisesRegex(guard.Incomplete, r"without recover\(\)"):
            self.new_process(read_back())


if __name__ == "__main__":
    unittest.main()
