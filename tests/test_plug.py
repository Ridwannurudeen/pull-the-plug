"""The agent and its revival, against the local span receiver and a scripted model.

PYTHONPATH=".;.deps" python -m unittest discover tests
"""

import os
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "spike"))

import sentry_sdk  # noqa: E402
from plug import sink  # noqa: E402

from plug import coder, revive  # noqa: E402
from plug.scripted import DONE, scripted  # noqa: E402
from plug.world import CORRECT, PLAN, World  # noqa: E402


def as_stored(span):
    """A span from the local receiver, shaped like one read back from Sentry."""
    return {
        "span_id": span["span_id"],
        "trace": span["trace_id"],
        "precise.start_ts": span["start_timestamp"],
        **span["attributes"],
    }


class PlugTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["SENTRY_DSN"] = sink.start()
        coder.init()

    def setUp(self):
        sink.SPANS.clear()
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def run_once(self, arm):
        world = World(self.folder / "world.db", reply_delay=(0, 0))
        journal = self.folder / "journal"
        answer = coder.run("test", world, coder.ARMS[arm], scripted, journal)
        sentry_sdk.flush(timeout=10)
        spans = sorted(map(as_stored, sink.SPANS), key=lambda s: s["precise.start_ts"])
        return world, answer, spans

    def cut_at_third_script(self, spans, keep):
        """What Sentry would hold if the process died during the third script."""
        runs = [
            i
            for i, s in enumerate(spans)
            if s.get("gen_ai.tool.name") == "run_script"
            and s["gen_ai.operation.name"] == keep
        ]
        return spans[: runs[2] + 1]

    def replay(self, world, spans, arm, last_effect=5):
        """Undo everything the dead run did after the cut, then revive it."""
        with world._connect() as db:
            db.execute("DELETE FROM effects WHERE id > ?", (last_effect,))
        return revive.resume(
            "test", spans, world, coder.ARMS[arm], scripted, self.folder / "journal"
        )

    def test_a_full_run_does_each_step_once(self):
        world, answer, _ = self.run_once("full")
        self.assertEqual(answer, DONE)
        self.assertEqual(len(world.effects()), 2 * len(PLAN))
        self.assertEqual((world.duplicates(), world.missing()), (0, 0))
        self.assertEqual(world.state(), CORRECT)

    def test_history_survives_the_round_trip(self):
        _, _, spans = self.run_once("full")
        messages, pending = revive.rebuild(spans)
        self.assertEqual(pending, [])
        self.assertEqual(messages[0], {"role": "user", "content": coder.TASK})
        self.assertEqual(messages[-1]["content"], DONE)
        self.assertEqual(sum(m["role"] == "tool" for m in messages), 1 + 3 * len(PLAN))

    def test_spans_cut_off_by_a_clean_stop_are_not_taken_as_finished(self):
        _, _, spans = self.run_once("stock")
        turn = [s for s in spans if s.get("gen_ai.operation.name") == "chat"][-1]
        call = [s for s in spans if s.get("gen_ai.operation.name") == "execute_tool"][-1]
        del turn["gen_ai.output.messages"], call["gen_ai.tool.call.result"]
        messages, pending = revive.rebuild(spans)
        self.assertEqual([c["function"]["name"] for c, _ in pending], ["add_changelog"])

    def test_revival_without_the_intent_runs_a_script_twice(self):
        world, _, spans = self.run_once("stock")
        # The dead run's last span is the read before the third script.
        runs = [s for s in spans if s.get("gen_ai.tool.name") == "run_script"]
        cut = spans[: spans.index(runs[2])]
        self.assertEqual(self.replay(world, cut, "stock"), DONE)
        self.assertEqual(world.duplicates(), 1)

    def test_revival_with_the_intent_asks_before_repeating(self):
        world, _, spans = self.run_once("full")
        cut = self.cut_at_third_script(spans, "tool_intent")
        self.assertEqual(self.replay(world, cut, "full"), DONE)
        self.assertEqual((world.duplicates(), world.missing()), (0, 0))

    def test_an_intent_whose_action_never_happened_is_carried_out_once(self):
        world, _, spans = self.run_once("full")
        cut = self.cut_at_third_script(spans, "tool_intent")
        self.replay(world, cut, "full", last_effect=4)
        self.assertEqual((world.duplicates(), world.missing()), (0, 0))
        self.assertEqual(
            world.lookup(cut[-1]["span_id"]), "script scripts/price_rise.sql: done"
        )

    def test_an_intent_without_a_key_stops_and_asks(self):
        world, _, spans = self.run_once("detect")
        cut = self.cut_at_third_script(spans, "tool_intent")
        self.assertTrue(self.replay(world, cut, "detect").startswith("paused"))
        self.assertEqual(world.duplicates(), 0)

    def test_a_key_made_from_the_request_loses_a_step_that_is_meant_to_repeat(self):
        world, answer, _ = self.run_once("request-key")
        self.assertEqual(answer, DONE)
        self.assertEqual(world.missing(), 2)
        self.assertEqual(world.state()["points"], 150)

    def test_revival_waits_for_the_span_the_service_saw(self):
        """A quiet trace that lacks the last action is late, not complete."""
        late = [{"span_id": "a"}], [{"span_id": "a"}, {"span_id": "b"}]
        reads = iter([late[0]] * 3 + [late[1]] * 3)
        with mock.patch.object(revive, "fetch", lambda _: next(reads)):
            spans = revive.settled("test", "b", quiet=0.02, pause=0.03)
        self.assertEqual(spans, late[1])
        with mock.patch.object(revive, "fetch", lambda _: late[0]):
            self.assertIsNone(
                revive.settled("test", "b", quiet=0.02, timeout=0.2, pause=0.03)
            )

    def test_the_local_journal_brings_a_run_back(self):
        world, _, _ = self.run_once("journal")
        journal = self.folder / "journal"
        lines = journal.read_text().splitlines()
        # Die after the third script ran and before its result was written.
        third = [i for i, line in enumerate(lines) if '"run_script"' in line][2]
        journal.write_text("\n".join(lines[: third + 1]) + "\n")
        self.assertEqual(self.replay(world, [], "journal"), DONE)
        self.assertEqual((world.duplicates(), world.missing()), (0, 0))


if __name__ == "__main__":
    unittest.main()
