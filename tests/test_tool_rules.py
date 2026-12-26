"""What a guarded tool has to do itself: raise a failure, and settle a doubt before it returns."""

import os
import unittest

import sentry_sdk
from sentry_sdk.ai import set_conversation_id

from plug import coder, guard, sink

RUN = "tool-rules-test"
held = []  # keys the service has
did = []  # what it did
lose_reply = []  # one entry per request whose reply is lost after it landed


def request(action):
    key = guard.current_key()
    if key not in held:
        held.append(key)
        did.append(action)
    if lose_reply:
        lose_reply.pop()
        raise TimeoutError("no reply")
    return "done"


@guard.guard
def tells_by_message(script):
    """Hands the failure to the model as a result, as many tools do."""
    try:
        return request(script)
    except TimeoutError as error:
        return f"error: {error}"


@guard.guard
def tells_by_raising(script):
    return request(script)


@guard.guard
def settles_first(script):
    """Asks again under the same key, and stops the run if it still cannot tell."""
    for _ in range(3):
        try:
            return request(script)
        except TimeoutError:
            continue
    raise guard.Stop("the shop did not answer: nobody knows whether this happened")


def read_back():
    sentry_sdk.flush(timeout=10)
    return sink.stored(RUN)


class ToolRulesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["SENTRY_DSN"] = sink.start()
        coder.init()

    def setUp(self):
        for each in (held, did, lose_reply, sink.SPANS, sink.EVENTS):
            each.clear()
        self.new_process()

    def new_process(self, spans=None):
        guard.forget()
        set_conversation_id(RUN)
        if spans is not None:
            guard.recover(spans)

    def test_a_failure_returned_as_a_message_makes_the_retry_a_second_action(self):
        lose_reply.append(True)
        self.assertEqual(tells_by_message("bonus.sql"), "error: no reply")
        tells_by_message("bonus.sql")  # the model tries again
        self.assertEqual(did, ["bonus.sql"] * 2)  # twice: the guard saw the first one return

    def test_a_failure_that_is_raised_keeps_the_key(self):
        lose_reply.append(True)
        with self.assertRaises(TimeoutError):
            tells_by_raising("bonus.sql")
        tells_by_raising("bonus.sql")  # the model tries again
        self.assertEqual(did, ["bonus.sql"])

    def test_a_raised_failure_the_model_does_not_retry_takes_the_next_like_action_for_it(self):
        lose_reply.append(True)
        with self.assertRaises(TimeoutError):
            tells_by_raising("bonus.sql")  # it landed, and the model moves on
        tells_by_raising("bonus.sql")  # the second one the plan asks for
        self.assertEqual(did, ["bonus.sql"])  # lost: nothing told the two apart

    def test_a_tool_that_settles_the_doubt_itself_lets_the_plan_repeat_the_action(self):
        lose_reply.append(True)
        self.assertEqual(settles_first("bonus.sql"), "done")  # the model sees no error
        self.assertEqual(settles_first("bonus.sql"), "done")  # the second one the plan asks for
        self.assertEqual(did, ["bonus.sql"] * 2)
        self.assertEqual(len(set(held)), 2)

    def test_a_tool_that_cannot_settle_it_stops_and_the_restart_does_each_once(self):
        lose_reply.extend([True] * 3)  # the first lands; no reply comes for any of them
        with self.assertRaises(guard.Stop):
            settles_first("bonus.sql")
        self.new_process(read_back())  # a replacement starts the job again
        self.assertEqual(settles_first("bonus.sql"), "done")
        self.assertEqual(settles_first("bonus.sql"), "done")
        self.assertEqual(did, ["bonus.sql"] * 2)


if __name__ == "__main__":
    unittest.main()
