"""A request that lands late, a record that cannot be read yet, and a process that is not dead.

Each test states the wanted outcome: every action once. With the intent's span ID as the
key they fail, because the replacement cannot read the key it would have to repeat.
"""

import collections
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import sentry_sdk
from sentry_sdk.ai import set_conversation_id

from plug import coder, guard, revive, sink, worker
from plug.scripted import scripted
from plug.world import World

RUN = "zombie-test"
log = []  # (key, action) in the order the service did them
flight = []  # (key, action) sent by a process that died before they landed
hold = set()  # actions whose request leaves and is held on the way


def land(key, action):
    """The service: each key once."""
    if key not in [k for k, _ in log]:
        log.append((key, action))


def service(action):
    if action in hold:
        flight.append((guard.current_key(), action))
        raise KeyboardInterrupt  # the process dies with the request on its way
    land(guard.current_key(), action)
    return "done"


def actions():
    return [action for _, action in log]


def held():
    return [key for key, _ in log]


@guard.guard
def owe(customer):
    return service(customer)


def read_back():
    sentry_sdk.flush(timeout=10)
    return sink.stored(RUN)


def intents(spans, customer):
    return [
        s
        for s in spans
        if s.get("gen_ai.operation.name") == "tool_intent" and customer in str(s)
    ]


class ZombieTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["SENTRY_DSN"] = sink.start()
        coder.init()

    def setUp(self):
        for each in (log, flight, hold, sink.SPANS, sink.EVENTS):
            each.clear()
        guard.forget()
        set_conversation_id(RUN)

    def new_process(self, spans=None):
        """A process that starts clean; with spans, it recovers them first."""
        guard.forget()
        set_conversation_id(RUN)
        if spans is not None:
            guard.recover(spans)

    def settled(self, spans, needs):
        with mock.patch.object(revive, "fetch", lambda _: spans):
            return revive.settled(RUN, needs, quiet=0.02, timeout=1, pause=0.03)

    def test_a_request_that_lands_after_the_revival_acted_is_not_done_twice(self):
        """The main case: intent accepted but unreadable, request still on its way."""
        owe("ana")
        hold.add("ben")
        with self.assertRaises(KeyboardInterrupt):
            owe("ben")
        hold.clear()
        spans = read_back()
        unreadable = intents(spans, "ben")
        self.assertEqual(len(unreadable), 1)
        seen = [s for s in spans if s not in unreadable]
        # The service has not seen ben's key, so `needs` cannot ask for its intent.
        self.new_process(self.settled(seen, held))
        owe("ana")
        owe("ben")
        for key, action in flight:  # the dead run's request arrives at last
            land(key, action)
        self.assertEqual(actions(), ["ana", "ben"])

    def test_a_service_that_cannot_list_its_keys_is_not_asked_twice(self):
        """needs=None: the action landed, its intent is unreadable, nobody can say so."""
        owe("ana")
        owe("ben")
        spans = read_back()
        seen = [s for s in spans if s not in intents(spans, "ben")]
        self.new_process(self.settled(seen, None))
        owe("ana")
        owe("ben")
        self.assertEqual(actions(), ["ana", "ben"])

    def test_a_run_that_was_not_dead_does_not_act_twice_beside_its_replacement(self):
        """The old process goes on after the replacement has read Sentry."""
        owe("ana")
        seen = read_back()
        old = _saved()
        self.new_process(seen)  # the replacement
        owe("ana")
        new = _saved()
        _restore(old)  # the old process, still alive, takes the next step
        owe("ben")
        _restore(new)  # and so does the replacement, which never saw that
        owe("ben")
        self.assertEqual(actions(), ["ana", "ben"])

    def test_the_same_process_starts_the_job_again_with_nothing_readable(self):
        """A worker gets its failed job once more, and Sentry cannot show the first try."""
        owe("ana")
        owe("ben")
        guard.recover([])
        for customer in ("ana", "ben", "cy"):
            owe(customer)
        self.assertEqual(actions(), ["ana", "ben", "cy"])

    def test_the_same_process_goes_on_after_an_unconfirmed_intent(self):
        with mock.patch.object(guard, "_send", side_effect=guard.Unsent):
            with self.assertRaises(guard.Unsent):
                owe("ana")
        guard.recover([])  # what the message says to do; Sentry shows nothing yet
        owe("ana")
        self.assertEqual(actions(), ["ana"])

    def test_recovering_nothing_needs_to_know_which_conversation(self):
        set_conversation_id(None)
        with self.assertRaisesRegex(guard.Unsent, "conversation id"):
            guard.recover([])

    def test_two_copies_started_clean_do_each_action_once(self):
        owe("ana")  # copy one
        one = _saved()
        self.new_process()  # copy two, started without reading anything
        owe("ana")
        owe("ben")
        _restore(one)  # copy one goes on
        owe("ben")
        self.assertEqual(actions(), ["ana", "ben"])

    def test_the_next_revival_is_not_stuck_after_a_late_intent(self):
        """After the main case, Sentry shows both intents of that step: it is one action."""
        owe("ana")
        hold.add("ben")
        with self.assertRaises(KeyboardInterrupt):
            owe("ben")
        hold.clear()
        spans = read_back()
        seen = [s for s in spans if s not in intents(spans, "ben")]
        self.new_process(seen)
        owe("ana")
        owe("ben")
        for key, action in flight:
            land(key, action)
        self.new_process(read_back())  # a third life: everything is readable now
        for customer in ("ana", "ben", "cy"):
            owe(customer)
        self.assertEqual(actions(), ["ana", "ben", "cy"])


NAMES = ("_replay", "_open", "_started", "_dead", "_unclaimed", "_occurrences")
NAMES += ("_sequence", "_unconfirmed", "_unshown")
NAMES += tuple(n for n in ("_twice", "_revived") if hasattr(guard, n))  # the patched tree's


def _copied(held):
    if isinstance(held, collections.defaultdict):
        inner = {key: type(value)(value) for key, value in held.items()}
        return collections.defaultdict(held.default_factory, inner)
    return type(held)(held)


def _saved():
    """One process's memory of the guard, to switch between two live processes."""
    return {name: _copied(getattr(guard, name)) for name in NAMES}


def _restore(saved):
    for name, value in saved.items():
        held = getattr(guard, name)
        held.clear()
        held.update(_copied(value))


class ResumeZombieTest(unittest.TestCase):
    """The same main case through plug.revive.resume, as plug.worker and the trials use."""

    @classmethod
    def setUpClass(cls):
        ZombieTest.setUpClass()

    def setUp(self):
        sink.SPANS.clear()
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.world = World(Path(folder.name) / "world.db", reply_delay=(0, 0))

    def die(self, point, n, arm):
        reached = []

        def mark(name, **data):
            reached.append(name)
            if name == point and reached.count(point) == n:
                raise KeyboardInterrupt

        with mock.patch.object(coder, "mark", mark):
            with self.assertRaises(KeyboardInterrupt):
                coder.run(RUN, self.world, coder.ARMS[arm], scripted)
        sentry_sdk.flush(timeout=10)
        return sink.stored(RUN)

    @unittest.expectedFailure
    def test_full_arm_a_request_that_lands_after_the_revival_acted(self):
        """The key of this arm is the intent's span ID, which the revival could not read."""
        # Dies right after the third intent was confirmed: its request is on the way.
        spans = self.die("intent_sent", 3, "full")
        late = [s for s in spans if s.get("gen_ai.operation.name") == "tool_intent"][-1]
        seen = [s for s in spans if s is not late]
        with mock.patch.object(revive, "fetch", lambda _: seen):
            worker.attempt(RUN, self.world, scripted, quiet=0, pause=0)
        # The dead run's request arrives at last, under the key of its unread intent.
        arguments = json.loads(late["gen_ai.tool.call.arguments"])
        self.world.call(late["gen_ai.tool.name"], arguments, late["span_id"])
        self.assertEqual(self.world.duplicates(), 0)

    def named(self, hide_turn):
        """The same with an arm whose key names the action. The request lands at the end."""
        made = []
        new_key = coder.new_key

        def recorded(call, arm, messages=()):
            made.append((call, new_key(call, arm, messages)))
            return made[-1][1]

        with mock.patch.object(coder, "new_key", recorded):
            spans = self.die("intent_sent", 3, "named")
        call, key = made[-1]  # what the dead run had on its way
        late = [s for s in spans if s.get("gen_ai.operation.name") == "tool_intent"][-1]
        hidden = [late]
        if hide_turn:  # the model turn that asked for it is unreadable too
            hidden.append([s for s in spans if s.get("gen_ai.output.messages")][-1])
        seen = [s for s in spans if s not in hidden]
        revive.resume(RUN, seen, self.world, coder.ARMS["named"], scripted)
        arguments = json.loads(call["function"]["arguments"])
        self.world.call(call["function"]["name"], arguments, key)
        self.assertEqual((self.world.duplicates(), self.world.missing()), (0, 0))

    @unittest.skipUnless("named" in coder.ARMS, "this tree has no arm that names the action")
    def test_named_arm_a_request_that_lands_after_the_revival_acted(self):
        self.named(hide_turn=False)

    @unittest.skipUnless("named" in coder.ARMS, "this tree has no arm that names the action")
    def test_named_arm_with_the_model_turn_unreadable_as_well(self):
        self.named(hide_turn=True)


if __name__ == "__main__":
    unittest.main()
