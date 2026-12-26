"""A job whose container dies: the next one finishes it, or Sentry Crons reports it."""

import functools
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import sentry_sdk

from plug import coder, guard, shop, sink, worker
from plug.scripted import DONE, scripted
from plug.world import CORRECT, World

ROOT = Path(__file__).resolve().parent.parent


class WorkerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["SENTRY_DSN"] = sink.start()
        coder.init()

    def setUp(self):
        for held in (sink.SPANS, sink.EVENTS, sink.CHECKINS):
            held.clear()
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        for name, value in (
            ("RUNS", Path(folder.name)),
            ("World", functools.partial(World, reply_delay=(0, 0))),
        ):
            patched = mock.patch.object(shop, name, value)
            patched.start()
            self.addCleanup(patched.stop)
        server = ThreadingHTTPServer(("127.0.0.1", 0), shop.Handler)
        server.RequestHandlerClass.log_message = lambda *args: None
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        environment = mock.patch.dict(
            os.environ,
            {
                "SENTRY_URL": os.environ["SENTRY_DSN"]
                .replace("public@", "")
                .removesuffix("/1"),
                "SENTRY_ORG": "local",
                "SENTRY_AUTH_TOKEN": "local-only",
                "PLUG_SHOP": f"http://127.0.0.1:{server.server_address[1]}",
                "PLUG_SHOP_TOKEN": "",
                "MODEL": "scripted",
            },
        )
        environment.start()
        self.addCleanup(environment.stop)

    def die(self, run_id, kill_at):
        """A first container, killed at a named point."""
        first = subprocess.run(
            [sys.executable, "-m", "plug.worker", "--run-id", run_id],
            cwd=ROOT,
            env=dict(os.environ, PLUG_KILL_AT=kill_at),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(first.returncode, 137, first.stderr)

    def take_over(self, run_id):
        """What the next container does, without the minute of waiting for quiet."""
        world = coder.world_for(run_id)
        with worker.watched(run_id):
            answer = worker.attempt(run_id, world, scripted, quiet=0.1, pause=0.05)
        sentry_sdk.flush(timeout=10)
        return world, answer

    def test_the_next_container_finishes_without_repeating_anything(self):
        for kill_at in ("chat:1", "intent:1", "intent_sent:3", "committed:5"):
            with self.subTest(kill_at):
                run_id = f"worker-{kill_at.replace(':', '-')}"
                self.die(run_id, kill_at)
                world, answer = self.take_over(run_id)
                self.assertEqual(answer, DONE)
                self.assertEqual((world.duplicates(), world.missing()), (0, 0))
                self.assertEqual(world.state(), CORRECT)

    def test_a_job_that_is_done_is_neither_repeated_nor_reported_dead(self):
        world, _ = self.take_over("worker-done")
        acted = world.effects()
        self.assertEqual(self.take_over("worker-done")[1], DONE)
        self.assertEqual(world.effects(), acted)
        self.assertEqual(sink.EVENTS, [])

    def test_a_death_nobody_takes_over_becomes_an_issue(self):
        self.die("worker-alone", "committed:5")
        self.assertEqual(sink.cron_issues(), [])
        (issue,) = sink.cron_issues(time.time() + 180)
        self.assertEqual(issue["title"], "Cron failure: agent-runs")
        self.assertIn("timeout", issue["reason"])

    def test_a_death_that_is_taken_over_opens_no_cron_issue(self):
        self.die("worker-taken", "committed:5")
        self.take_over("worker-taken")
        self.assertEqual(len({c["check_in_id"] for _, c in sink.CHECKINS}), 1)
        self.assertEqual(sink.cron_issues(time.time() + 86400), [])

    def test_the_check_in_is_renewed_while_the_job_runs(self):
        with mock.patch.object(worker, "BEAT", 0.02):
            with worker.watched("worker-long"):
                time.sleep(0.5)
        sentry_sdk.flush(timeout=10)
        statuses = [c["status"] for _, c in sink.CHECKINS]
        self.assertGreater(statuses.count("in_progress"), 2)
        self.assertEqual(statuses[-1], "ok")
        self.assertEqual(statuses.count("ok"), 1)

    def test_a_stop_signal_leaves_the_check_in_open(self):
        with self.assertRaises(SystemExit):
            with worker.watched("worker-stopped"):
                sys.exit(0)
        sentry_sdk.flush(timeout=10)
        self.assertEqual([c["status"] for _, c in sink.CHECKINS], ["in_progress"])

    def test_a_record_with_a_gap_stops_the_job_and_is_reported_at_once(self):
        with mock.patch.object(worker.revive, "settled", lambda *a, **k: None):
            with self.assertRaises(guard.Incomplete):
                self.take_over("worker-gap")
        sentry_sdk.flush(timeout=10)
        (issue,) = sink.cron_issues()
        self.assertIn("error", issue["reason"])


class CronRulesTest(unittest.TestCase):
    """The receiver judges check-ins as Sentry's own code does."""

    def issues(self, *sent, now):
        sink.CHECKINS[:] = [
            (
                at,
                {
                    "monitor_slug": worker.MONITOR,
                    "check_in_id": name,
                    "status": status,
                    "monitor_config": worker.CONFIG,
                },
            )
            for at, name, status in sent
        ]
        self.addCleanup(sink.CHECKINS.clear)
        return sink.cron_issues(now)

    def test_a_renewal_moves_the_deadline(self):
        beats = (59, "a", "in_progress"), (119, "a", "in_progress")
        self.assertEqual(self.issues(*beats, now=239), [])
        self.assertEqual(len(self.issues(*beats, now=240)), 1)

    def test_an_overdue_check_in_cannot_be_renewed_or_closed(self):
        late = (0, "a", "in_progress"), (200, "a", "in_progress"), (210, "a", "ok")
        (issue,) = self.issues(*late, now=1000)
        self.assertTrue(issue["open"])

    def test_the_next_job_to_succeed_resolves_the_issue(self):
        sent = (0, "a", "in_progress"), (200, "b", "in_progress"), (210, "b", "ok")
        (issue,) = self.issues(*sent, now=1000)
        self.assertFalse(issue["open"])

    def test_a_job_started_later_that_finishes_first_hides_a_death(self):
        sent = (0, "a", "in_progress"), (10, "b", "in_progress"), (20, "b", "ok")
        self.assertEqual(self.issues(*sent, now=1000), [])


if __name__ == "__main__":
    unittest.main()
