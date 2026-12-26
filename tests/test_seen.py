"""seen_before(): the service says it had the key, and Sentry's record must agree."""

import os
import unittest

import sentry_sdk
from sentry_sdk.ai import set_conversation_id

from plug import coder, guard, sink

RUN = "seen-test"
held = []  # keys the service has, in the order it took them
did = []  # what it did
lose_reply = []  # non-empty: the next request lands and its reply is lost
on_its_way = []  # non-empty: the next request is still travelling when its sender dies
flying = []  # such requests, until land() delivers them


def request(action):
    """A service with idempotency keys that says when it had the key already."""
    key = guard.current_key()
    if on_its_way:
        on_its_way.pop()
        flying.append((key, action))
        raise ConnectionError("no reply")
    seen = key in held
    if not seen:
        held.append(key)
        did.append(action)
    if lose_reply:
        lose_reply.pop()
        raise ConnectionError("no reply")
    return seen


def land():
    """The requests that were on their way arrive."""
    while flying:
        key, action = flying.pop()
        if key not in held:
            held.append(key)
            did.append(action)


@guard.guard(identity=("customer",))
def grant(customer, note=""):
    if request(customer):
        guard.seen_before()
    return "done"


@guard.guard(identity=("customer",))
def grant_patiently(customer):
    """Retries inside the tool: only its first request can tell of another process."""
    for tries in range(3):
        try:
            seen = request(customer)
        except ConnectionError:
            continue
        if seen and tries == 0:
            guard.seen_before()
        return "done"
    raise guard.Stop("the service did not answer")


def read_back():
    sentry_sdk.flush(timeout=10)
    return sink.stored(RUN)


def without_intents(spans):
    return [s for s in spans if s.get("gen_ai.operation.name") != "tool_intent"]


class SeenTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["SENTRY_DSN"] = sink.start()
        coder.init()

    def setUp(self):
        for each in (held, did, lose_reply, on_its_way, flying, sink.SPANS, sink.EVENTS):
            each.clear()
        self.new_process()

    def new_process(self, spans=None):
        guard.forget()
        set_conversation_id(RUN)
        if spans is not None:
            guard.recover(spans)

    def test_an_action_the_record_does_not_show_yet_stops_and_is_done_once(self):
        grant("ana")  # lands; the process dies; Sentry cannot show the intent yet
        self.new_process(without_intents(read_back()))
        with self.assertRaises(guard.Incomplete):
            grant("ana")
        self.new_process(read_back())  # later, with the record complete
        self.assertEqual(grant("ana"), "done")
        self.assertEqual(grant("ben"), "done")
        self.assertEqual(did, ["ana", "ben"])

    def test_a_request_that_lands_late_is_dropped_and_nothing_stops(self):
        on_its_way.append(True)
        with self.assertRaises(ConnectionError):
            grant("ana")  # the request leaves, and the process dies before it lands
        self.new_process(without_intents(read_back()))
        self.assertEqual(grant("ana"), "done")  # the service had not seen the key
        land()  # the dead run's request arrives under the same key
        self.assertEqual(did, ["ana"])

    def test_a_second_job_on_the_same_id_stops_at_its_first_like_action(self):
        grant("ana")  # the first job
        self.new_process()  # a second job that reuses the id
        with self.assertRaises(guard.Incomplete):
            grant("ana")
        self.assertEqual(did, ["ana"])
        with self.assertRaisesRegex(guard.Incomplete, "from nothing"):
            self.new_process(read_back())

    def test_after_that_stop_the_job_does_nothing_more_until_it_is_recovered(self):
        grant("ana")
        self.new_process()
        for customer in ("ana", "ana", "ben"):  # the app tries again, then goes on
            with self.assertRaises(guard.Incomplete):
                grant(customer)
        self.assertEqual(did, ["ana"])
        spans = [s for s in read_back() if s["trace"] == read_back()[0]["trace"]]
        guard.recover(spans[:1])
        for customer in ("ana", "ben"):
            grant(customer)
        self.assertEqual(did, ["ana", "ben"])

    def test_a_retry_by_the_agent_after_a_lost_reply_passes(self):
        lose_reply.append(True)
        with self.assertRaises(ConnectionError):
            grant("ana")
        self.assertEqual(grant("ana"), "done")
        self.assertEqual(did, ["ana"])

    def test_a_retry_inside_the_tool_passes(self):
        lose_reply.append(True)
        self.assertEqual(grant_patiently("ana"), "done")
        self.assertEqual(did, ["ana"])

    def test_a_call_the_dead_run_announced_passes(self):
        grant("ana")
        self.new_process(read_back())
        self.assertEqual(grant("ana"), "done")
        self.assertEqual(did, ["ana"])

    def test_a_second_like_action_is_new_and_passes(self):
        grant("ana")
        self.assertEqual(grant("ana"), "done")
        self.assertEqual(did, ["ana", "ana"])


if __name__ == "__main__":
    unittest.main()
