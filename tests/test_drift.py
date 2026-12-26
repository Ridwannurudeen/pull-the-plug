"""A revived model that does not repeat itself, and what each kind of key makes of it."""

import json
import sys
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from importlib.machinery import PathFinder

from plug import coder, sink

sys.path.insert(0, str(coder.ROOT / "spike"))

FRAMEWORKS = ("openai_agents", "pydantic_ai", "langgraph")
SECOND_BONUS = 9  # the ninth action: step 5's script has run, its entry is not written


@unittest.skipUnless(
    PathFinder.find_spec("dbos", [*sys.path, str(coder.ROOT / ".deps-frameworks")]),
    "needs requirements-frameworks.txt",
)
class DriftTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dsn = sink.start()

    def outcomes(self, *cells):
        """How the revived run ended in each cell, and how the one after a stop did."""
        import drift

        stamp = f"test-{uuid.uuid4().hex[:8]}"
        with ThreadPoolExecutor(6) as pool:
            rows = pool.map(lambda cell: drift.trial(stamp, self.dsn, *cell), cells)
            return [
                (row["outcome"], row.get("revived_again", {}).get("outcome"))
                for row in rows
            ]

    def test_a_skipped_read_shifts_a_step_key_and_no_other(self):
        for key in ("step", "count", "plan", "guard"):
            cells = [(f, "read-skipped", key, "lost", SECOND_BONUS) for f in FRAMEWORKS]
            outcome = "wrong" if key == "step" else "right"
            with self.subTest(key):
                self.assertEqual(self.outcomes(*cells), [(outcome, None)] * 3)

    def test_a_framework_that_kept_its_state_is_not_affected(self):
        cells = [(f, "read-skipped", "step", "kept", SECOND_BONUS) for f in FRAMEWORKS]
        self.assertEqual(self.outcomes(*cells), [("right", None)] * 3)

    def test_the_guard_stops_at_a_call_the_dead_run_did_not_make(self):
        done = self.outcomes(
            ("langgraph", "wrong-file", "guard", "lost", 4),
            ("langgraph", "wrong-file-dead", "guard", "lost", 4),
            ("langgraph", "words", "guard-all", "lost", 4),
        )
        # A slip of the dead run is in the record for good, and so is its wording.
        self.assertEqual(
            done, [("stopped", "right"), ("stopped", "stopped"), ("stopped", "stopped")]
        )

    def test_checking_the_arguments_first_avoids_that_stop(self):
        done = self.outcomes(
            ("langgraph", "wrong-file", "guard-checked", "lost", 4),
            ("langgraph", "wrong-file-dead", "guard-checked", "lost", 4),
        )
        self.assertEqual(done, [("right", None)] * 2)

    def test_a_script_asked_for_twice_by_choice_runs_twice(self):
        done = self.outcomes(
            ("langgraph", "script-twice", "guard", "lost", 4),
            ("langgraph", "script-twice", "count", "lost", 4),
        )
        self.assertEqual(done, [("wrong", None)] * 2)


class RealDriftTest(unittest.TestCase):
    def test_the_published_runs_give_the_published_count(self):
        import real_drift

        runs = list(real_drift.continued())
        reads = list(real_drift.second_reads(runs))
        for revived, due, skipped in ((False, 71, 0), (True, 186, 4)):
            of_these = [skip for _, again, skip in reads if again == revived]
            self.assertEqual((len(of_these), sum(of_these)), (due, skipped))
        self.assertFalse(any(map(real_drift.departed, runs)))
        out = json.loads(real_drift.OUT.read_text())
        self.assertEqual(out["continued"], runs)
        summary = real_drift.counted(out["restarts"], out["guarded"], runs)
        self.assertEqual(out["summary"], summary)


if __name__ == "__main__":
    unittest.main()
