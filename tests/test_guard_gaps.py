"""Records with holes, repeats or strangers in them: nothing may run twice or be lost."""

import json
import os
import tempfile
import threading
import time
import unittest
import warnings
from pathlib import Path
from unittest import mock

import sentry_sdk
from sentry_sdk.ai import set_conversation_id

from plug import coder, guard, revive, sink, worker
from plug.scripted import DONE, scripted
from plug.world import World

RUN = "gaps-test"
log = []  # (key, action) in the order the service did them
slow = {}  # action: what the service waits for before doing it
shipped = []  # what the service without keys did
asking = []  # what its next answer waits for
failing = []  # what its next call waits for before it fails


def service(action):
    """A service that does each key once."""
    if action in slow:
        slow[action].wait(5)
    if guard.current_key() not in held():
        log.append((guard.current_key(), action))
    return "done"


def held():
    return [key for key, _ in log]


def actions():
    return [action for _, action in log]


@guard.guard
def credit(customer):
    return service(customer)


@guard.guard(identity=("customer",))
def pay(customer, what):
    return service(what)


@guard.guard
def book(seat, cls):
    return service(cls)


def holds(nth, customer):
    """A service without keys: it counts."""
    if asking:
        asking.pop().wait(5)
    return shipped.count(customer) >= nth


@guard.guard(happened=holds)
def ship(customer):
    if failing:
        failing.pop().wait(5)
        raise TimeoutError
    shipped.append(customer)


class Shop:
    def refund(self, amount):
        service(amount)


def read_back():
    sentry_sdk.flush(timeout=10)
    return sink.stored(RUN)


class GapsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["SENTRY_DSN"] = sink.start()
        coder.init()

    def setUp(self):
        sentry_sdk.flush(timeout=10)  # or a span of the last test arrives in this one
        for each in (log, slow, shipped, asking, failing, sink.SPANS, sink.EVENTS):
            each.clear()
        guard.forget()
        set_conversation_id(RUN)

    def settled(self, spans, needs, timeout=1):
        with mock.patch.object(revive, "fetch", lambda _: spans):
            return revive.settled(RUN, needs, quiet=0.02, timeout=timeout, pause=0.03)

    def announce_only(self, customer, *more, tool=credit):
        """The process dies between announcing the call and making it."""
        with mock.patch.object(guard, "_key") as unreachable:
            unreachable.set.side_effect = KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                tool(customer, *more)

    def beside(self, tool, customer):
        """The call in a thread and a span of its own."""

        def call():
            set_conversation_id(RUN)
            with sentry_sdk.start_span(name=customer, parent_span=None):
                try:
                    tool(customer)
                except TimeoutError:
                    pass

        thread = threading.Thread(target=call)
        thread.start()
        return thread

    def test_an_intent_that_turns_up_after_the_next_run_took_its_number_is_one_action(self):
        credit("ana")
        credit("ben")
        self.announce_only("cy")
        late = read_back()[-1]
        known = [s for s in read_back() if s["span_id"] != late["span_id"]]
        # The first revival cannot see the last intent, and the service has not either.
        guard.recover(self.settled(known, held))
        for customer in ("ana", "ben", "cy"):
            credit(customer)
        self.assertEqual(actions(), ["ana", "ben", "cy"])
        # Both intents of that step name one action, with one key.
        guard.recover(self.settled(read_back(), held))
        for customer in ("ana", "ben", "cy", "dee"):
            credit(customer)
        self.assertEqual(actions(), ["ana", "ben", "cy", "dee"])

    def test_a_second_process_that_did_not_recover_stops_every_revival(self):
        credit("ana")
        guard.forget()  # what a new process knows
        credit("ben")
        for _ in range(2):
            with self.assertRaisesRegex(guard.Incomplete, r"without recover\(\)"):
                guard.recover(read_back())
        self.assertEqual(actions(), ["ana", "ben"])

    def test_an_intent_overtaken_by_an_earlier_one_is_waited_for(self):
        credit("ana")
        slow["ben"] = threading.Event()

        def call(customer):
            set_conversation_id(RUN)
            with sentry_sdk.start_span(name=customer, parent_span=None):
                credit(customer)

        ben = threading.Thread(target=call, args=("ben",))
        ben.start()
        while not any("ben" in str(s) for s in sink.stored(RUN)):
            time.sleep(0.01)
        call("cy")
        slow["ben"].set()
        ben.join()
        self.assertEqual(actions(), ["ana", "cy", "ben"])
        spans = read_back()
        known = [
            s
            for s in spans
            if s.get("gen_ai.operation.name") != "tool_intent" or "cy" not in str(s)
        ]
        self.assertIsNone(self.settled(known, held(), timeout=0.2))
        self.assertIsNone(self.settled(known, held, timeout=0.2))
        self.assertEqual(self.settled(spans, held), spans)

    def test_an_action_that_lands_during_the_wait_is_waited_for(self):
        credit("ana")
        spans = read_back()
        answers = iter([held(), [*held(), "landed late"]])
        self.assertEqual(self.settled(spans, lambda: next(answers)), spans)
        self.assertIsNone(self.settled(spans, lambda: next(answers), timeout=0.02))

    def test_a_service_that_has_done_nothing_has_no_key_to_wait_for(self):
        credit("ana")
        spans = read_back()
        for needs in (None, [], [None], [log[0][0], None], log[0][0]):
            self.assertEqual(self.settled(spans, needs), spans)

    def test_a_span_read_twice_is_one_action(self):
        credit("ana")
        spans = read_back()
        guard.recover([*spans, *spans])
        credit("ana")
        credit("ana")  # a new action
        self.assertEqual(actions(), ["ana", "ana"])

    def test_pages_that_overlap_give_each_span_once(self):
        pages = iter([["a", "b"], ["b", "c"]])

        class Response:
            def __init__(self, ids, more):
                self.spans = [{"span_id": i} for i in ids]
                following = '<http://next>; rel="next"; results="true"'
                self.headers = {"Link": following if more else ""}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def read(self):
                return json.dumps({"spans": self.spans}).encode()

        def urlopen(*args, **kwargs):
            page = next(pages)
            return Response(page, more="a" in page)

        with (
            mock.patch.object(revive.urllib.request, "urlopen", urlopen),
            mock.patch.dict(os.environ, SENTRY_ORG="local", SENTRY_AUTH_TOKEN="none"),
        ):
            spans = revive.fetch(RUN)
        self.assertEqual([s["span_id"] for s in spans], ["a", "b", "c"])

    def test_an_identity_cannot_name_the_object(self):
        for names in (("self", "amount"), ("self",)):
            with self.assertRaises(ValueError):
                guard.guard(identity=names)(Shop.refund)

    def test_a_death_before_the_first_action_is_reported(self):
        with coder.span("chat", "chat"):
            pass
        spans = read_back()
        guard.recover(spans)
        sentry_sdk.flush(timeout=10)
        (issue,) = sink.EVENTS
        self.assertEqual(issue["tags"]["dead_trace_id"], spans[0]["trace"])
        self.assertEqual(issue["tags"]["last_announced_tool"], "none")

    def test_a_run_whose_intent_got_no_receipt_takes_no_further_action(self):
        """Sentry may hold that intent, so a second one would leave two for one action."""
        with mock.patch.object(guard, "_send", side_effect=guard.Unsent):
            with self.assertRaises(guard.Unsent):
                credit("ana")
        for customer in ("ana", "ben"):
            with self.assertRaises(guard.Unsent):
                credit(customer)
        guard.recover(read_back())
        credit("ana")
        self.assertEqual(actions(), ["ana"])

    def test_a_recovered_run_without_intents_starts_from_nothing(self):
        with mock.patch.object(guard, "_send", side_effect=guard.Unsent):
            with self.assertRaises(guard.Unsent):
                credit("ana")
        with coder.span("chat", "chat"):
            pass
        spans = read_back()
        # Sentry turned the intent away for good.
        guard.recover([s for s in spans if s["gen_ai.operation.name"] == "chat"])
        credit("ana")
        self.assertEqual(actions(), ["ana"])
        self.assertEqual(read_back()[-1]["span.name"], "tool_intent credit 1 revived")

    def test_keys_go_back_by_number_whatever_the_clocks_said(self):
        pay("ana", "refund")
        self.announce_only("ana", "bonus", tool=pay)
        spans = read_back()
        spans[-1]["precise.start_ts"] -= 1000  # a revival on a machine that is slow
        guard.recover(spans)
        pay("ana", "refund")
        pay("ana", "bonus")
        self.assertEqual(actions(), ["refund", "bonus"])

    def test_an_ordinary_argument_called_cls_counts(self):
        book(1, "economy")
        self.announce_only(1, "first", tool=book)
        guard.recover(read_back())
        book(1, "first")
        book(1, "economy")
        self.assertEqual(actions(), ["economy", "first"])
        guard.guard(identity=("cls",))(book.__wrapped__)

    def test_a_secret_set_only_for_the_revival_still_matches(self):
        ship("ana")
        with mock.patch.dict(os.environ, PLUG_SECRET="test-secret"):
            guard.recover(read_back())
            ship("ana")
            self.announce_only("ana", tool=ship)
            guard.recover(read_back())
            ship("ana")
            ship("ana")
        self.assertEqual(shipped, ["ana", "ana"])

    def test_the_same_call_side_by_side_is_counted_right_without_keys(self):
        ship("ana")
        ship("ana")
        shipped.clear()  # neither arrived
        guard.recover(read_back())
        asking.append(threading.Event())
        answer = asking[0]
        first = self.beside(ship, "ana")
        while asking:
            time.sleep(0.01)
        second = self.beside(ship, "ana")
        time.sleep(0.5)
        answer.set()
        first.join()
        second.join()
        self.assertEqual(shipped, ["ana", "ana"])

    def test_a_retry_beside_its_twin_is_counted_right_without_keys(self):
        failing.append(threading.Event())
        failure = failing[0]
        first = self.beside(ship, "ana")
        while failing:
            time.sleep(0.01)
        second = self.beside(ship, "ana")
        time.sleep(0.5)
        failure.set()
        first.join()
        second.join()
        ship("ana")  # the retry
        self.assertEqual(shipped, ["ana", "ana"])

    def test_without_keys_an_action_sentry_does_not_show_stops(self):
        ship("ana")
        ship("ben")
        spans = read_back()
        guard.recover([s for s in spans if "ben" not in str(s)])
        ship("ana")
        for customer in ("ben", "ben", "cy"):  # and stays stopped
            with self.assertRaises(guard.Incomplete):
                ship(customer)
        self.assertEqual(shipped, ["ana", "ben"])

    def test_what_would_only_run_later_is_refused(self):
        def sends(customer):
            yield shipped.append(customer)

        async def sends_soon(customer):
            yield shipped.append(customer)

        for tool in (sends, sends_soon):
            with self.assertRaises(TypeError):
                guard.guard(tool)

        async def later(*arguments):
            shipped.append(arguments)

        def soon(customer):
            return later(customer)

        def asks(customer):
            shipped.append(customer)

        for tool, happened in ((soon, None), (asks, lambda *a: later(*a))):
            with self.assertRaises(guard.Stop), warnings.catch_warnings(action="ignore"):
                guard.guard(tool, happened=happened)("ana")
        self.assertEqual(shipped, [])


def two_calls(messages):
    """A model that asks for the same script twice in one turn."""
    time.sleep(0.05)  # so that span start times differ
    if messages[-1]["role"] == "tool":
        return {"role": "assistant", "content": DONE}, {}
    path = "scripts/loyalty_bonus.sql"
    call = {"name": "run_script", "arguments": json.dumps({"path": path})}
    calls = [{"id": i, "type": "function", "function": call} for i in ("a", "b")]
    return {"role": "assistant", "content": "", "tool_calls": calls}, {}


class RebuildTest(unittest.TestCase):
    """The agent of plug.coder, brought back by rebuilding its conversation."""

    @classmethod
    def setUpClass(cls):
        GapsTest.setUpClass()

    def setUp(self):
        sentry_sdk.flush(timeout=10)
        sink.SPANS.clear()
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.world = World(Path(folder.name) / "world.db", reply_delay=(0, 0))
        self.full = coder.ARMS["full"]

    def die(self, point, n):
        return self.life(
            lambda: coder.run(RUN, self.world, self.full, scripted), point, n
        )

    def life(self, run, point, n=1):
        """Run until the nth time a point is reached."""
        reached = []

        def mark(name, **data):
            reached.append(name)
            if name == point and reached.count(point) == n:
                raise KeyboardInterrupt

        self.world.committed = lambda: mark("committed")
        with mock.patch.object(coder, "mark", mark):
            with self.assertRaises(KeyboardInterrupt):
                run()
        self.world.committed = lambda: None
        return read_back()

    def attempt(self, spans):
        with mock.patch.object(revive, "fetch", lambda _: spans):
            return worker.attempt(RUN, self.world, scripted, quiet=0, pause=0)

    def test_an_intent_whose_model_turn_is_missing_stops(self):
        for n in (1, 3):  # the first turn that acted, and a later one
            with self.subTest(n):
                self.setUp()
                spans = self.die("committed", n)
                chats = [s for s in spans if s.get("gen_ai.output.messages")]
                with self.assertRaises(guard.Incomplete):
                    self.attempt([s for s in spans if s is not chats[-1]])
                self.assertEqual(len(self.world.effects()), n)

    def test_intents_without_any_model_turn_stop(self):
        spans = self.die("committed", 1)
        with self.assertRaises(guard.Incomplete):
            self.attempt([s for s in spans if not s.get("gen_ai.output.messages")])

    def test_an_intent_for_another_call_than_the_turn_made_stops(self):
        spans = self.die("committed", 3)
        intent = [s for s in spans if s.get("gen_ai.operation.name") == "tool_intent"][-1]
        intent["gen_ai.tool.call.arguments"] = '{"path": "scripts/restock.sql"}'
        with self.assertRaises(guard.Incomplete):
            self.attempt(spans)

    def test_an_old_intent_that_turns_up_after_the_next_run_acted_stops(self):
        spans = self.die("intent_sent", 3)
        late = [s for s in spans if s.get("gen_ai.operation.name") == "tool_intent"][-1]
        self.world.committed = mock.Mock(side_effect=KeyboardInterrupt)
        with self.assertRaises(KeyboardInterrupt):
            self.attempt([s for s in spans if s is not late])
        self.world.committed = lambda: None
        self.assertEqual(len(self.world.effects()), 3)
        with self.assertRaises(guard.Incomplete):
            self.attempt(read_back())
        self.assertEqual(self.world.duplicates(), 0)

    def test_a_result_reported_twice_does_not_stand_for_the_next_call(self):
        """Two deaths in one turn with two calls: each life reported the first of them."""
        spans = self.life(
            lambda: coder.run(RUN, self.world, self.full, two_calls), "result"
        )
        late = [s for s in spans if s.get("gen_ai.tool.call.result")][-1]
        seen = [s for s in spans if s is not late]
        spans = self.life(
            lambda: revive.resume(RUN, seen, self.world, self.full, two_calls),
            "intent_sent",
        )
        self.assertEqual(len(self.world.effects()), 1)
        revive.resume(RUN, spans, self.world, self.full, two_calls)
        self.assertEqual(self.world.state()["points"], 200)

    def test_a_result_does_not_stand_for_the_call_of_an_earlier_life(self):
        """Two identical calls in one turn, and the first life's intent turns up late."""
        spans = self.life(
            lambda: coder.run(RUN, self.world, self.full, two_calls), "intent_sent"
        )
        late = [s for s in spans if s["gen_ai.operation.name"] == "tool_intent"]
        seen = [s for s in spans if s not in late]
        spans = self.life(
            lambda: revive.resume(RUN, seen, self.world, self.full, two_calls), "result"
        )
        self.assertEqual(len(self.world.effects()), 1)
        revive.resume(RUN, spans, self.world, self.full, two_calls)
        self.assertEqual(self.world.state()["points"], 200)

    def test_a_result_no_intent_goes_with_stops(self):
        """Three deaths: the same script in two turns, and the second turn comes late."""

        def two_turns(messages):
            reply, usage = two_calls(messages[:1])
            if len(messages) > 3:
                return {"role": "assistant", "content": DONE}, usage
            del reply["tool_calls"][1:]
            return reply, usage

        def resume(spans):
            return revive.resume(RUN, spans, self.world, self.full, two_turns)

        first = self.life(
            lambda: coder.run(RUN, self.world, self.full, two_turns), "committed"
        )
        self.life(lambda: resume(first), "chat")
        # The next life does not see that second turn, so it reports the first again.
        time.sleep(0.05)
        spans = self.life(lambda: resume(first), "flushed")
        with self.assertRaises(guard.Incomplete):
            resume(spans)
        self.assertEqual(len(self.world.effects()), 1)

    def test_a_result_older_than_the_intent_does_not_answer_it(self):
        """The same three deaths, but the third life also announced the second call."""

        def span(trace, operation, start):
            return {
                "span_id": operation,
                "trace": trace,
                "precise.start_ts": start,
                "gen_ai.operation.name": operation,
                "gen_ai.tool.name": "run_script",
                "gen_ai.tool.call.arguments": "{}",
            }

        turn = span("second", "chat", 1)
        call = {"type": "tool_call", "id": "b", "name": "run_script", "arguments": "{}"}
        turn["gen_ai.input.messages"] = "[]"
        turn["gen_ai.output.messages"] = json.dumps(
            [{"role": "assistant", "parts": [call]}]
        )
        result = span("third", "execute_tool", 2)
        result["gen_ai.tool.call.result"] = "done"
        intent = span("third", "tool_intent", 3)
        pending = revive.rebuild([turn, result, intent])[1]
        self.assertEqual([key for _, key in pending], ["tool_intent"])
        result["precise.start_ts"] = 4
        self.assertEqual(revive.rebuild([turn, result, intent])[1], [])

    def test_a_revival_on_a_machine_with_a_slow_clock_does_not_repeat_it(self):
        """The first life's last turn then looks later than all the second one did."""
        first = self.die("committed", 1)
        self.world.committed = mock.Mock(side_effect=[None, KeyboardInterrupt])
        with self.assertRaises(KeyboardInterrupt):
            self.attempt(first)
        self.world.committed = lambda: None
        spans = read_back()
        for span in spans:
            if span["trace"] != first[0]["trace"]:
                span["precise.start_ts"] -= 1000
        with self.assertRaises(guard.Incomplete):
            self.attempt(spans)
        self.assertEqual(self.world.duplicates(), 0)

    def test_two_deaths_in_one_turn_do_not_leave_the_named_arm_stuck(self):
        """The intent of the open call is readable, so it is not announced again."""
        named = coder.ARMS["named"]
        for point in ("intent_sent", "committed", "result"):
            with self.subTest(point):
                self.setUp()
                spans = self.life(
                    lambda: coder.run(RUN, self.world, named, scripted), "intent_sent", 3
                )
                # Counted from here: the first of these that the second life reaches.
                spans = self.life(
                    lambda: revive.resume(RUN, spans, self.world, named, scripted), point
                )
                revive.resume(RUN, spans, self.world, named, scripted)
                self.assertEqual((self.world.duplicates(), self.world.missing()), (0, 0))

    def scripted_calls(self, *calls):
        """A model that makes these calls, (id, name, arguments), one in a turn."""

        def model(messages):
            time.sleep(0.02)
            turn = sum(m["role"] == "tool" for m in messages)
            if turn == len(calls):
                return {"role": "assistant", "content": DONE}, {}
            key, name, arguments = calls[turn]
            call = {"name": name, "arguments": arguments}
            asked = [{"id": key, "type": "function", "function": call}]
            return {"role": "assistant", "content": "", "tool_calls": asked}, {}

        return model

    def test_a_malformed_call_does_not_stop_the_named_arm(self):
        bonus = json.dumps({"path": "scripts/loyalty_bonus.sql"})
        model = self.scripted_calls(
            ("a", "read_file", ""),
            ("b", "run_script", bonus),
            ("c", "run_script", ""),
            ("d", "run_script", bonus),
        )
        named = coder.ARMS["named"]
        spans = self.life(
            lambda: coder.run(RUN, self.world, named, model), "committed", 2
        )
        revive.resume(RUN, spans, self.world, named, model)
        self.assertEqual(self.world.state()["points"], 200)

    def test_a_server_that_uses_a_call_id_again_does_not_lose_an_action(self):
        bonus = json.dumps({"path": "scripts/loyalty_bonus.sql"})
        typo = json.dumps({"path": "scripts/typo.sql"})
        model = self.scripted_calls(
            ("call_0", "run_script", bonus),
            ("call_0", "read_file", typo),
            ("call_0", "run_script", bonus),
        )
        coder.run(RUN, self.world, coder.ARMS["named"], model)
        self.assertEqual(self.world.state()["points"], 200)


class KeysTest(unittest.TestCase):
    def test_the_shop_names_every_key_it_holds(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            world = World(Path(folder) / "world.db", reply_delay=(0, 0))
            self.assertEqual(world.keys(), [])
            for key in ("one", None, "two"):
                world.call("run_script", {"path": "scripts/restock.sql"}, key)
            self.assertEqual(world.keys(), ["one", "two"])


if __name__ == "__main__":
    unittest.main()
