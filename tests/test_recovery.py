"""The frameworks' own crash recovery: it resumes, and only a key makes a repeat harmless."""

import contextlib
import os
import subprocess
import sys
import unittest
import uuid
from importlib.machinery import PathFinder

from plug import coder
from plug.world import CORRECT, World

AGENTS = coder.ROOT / "examples" / "framework_agents.py"


@unittest.skipUnless(
    PathFinder.find_spec("dbos", [*sys.path, str(coder.ROOT / ".deps-frameworks")]),
    "needs requirements-frameworks.txt",
)
class RecoveryTest(unittest.TestCase):
    def revived(self, framework, key):
        """The shop after a kill at the third action and one more start."""
        run_id = f"test-{uuid.uuid4().hex[:8]}"
        self.addCleanup(self.clean, run_id)
        command = [sys.executable, str(AGENTS), "--framework", framework]
        command += ["--run-id", run_id, "--recovery", key]
        nowhere = dict(os.environ, SENTRY_DSN="http://public@127.0.0.1:9/1")
        for kill_at, code in (("committed:3", 137), ("", 0)):
            env = dict(nowhere, PLUG_KILL_AT=kill_at)
            done = subprocess.run(command, env=env, capture_output=True, text=True)
            self.assertEqual(done.returncode, code, done.stderr[-1500:])
        return World(coder.path_for(run_id, "db"))

    def clean(self, run_id):
        for path in (coder.ROOT / "runs").glob(f"{run_id}.*"):
            with contextlib.suppress(PermissionError):  # sqlite on Windows
                path.unlink()

    def test_without_a_key_only_the_last_action_repeats(self):
        for framework in ("langgraph", "pydantic_ai", "openai_agents"):
            with self.subTest(framework):
                world = self.revived(framework, "none")
                self.assertEqual((world.duplicates(), world.missing()), (1, 0))

    def test_with_the_documented_key_nothing_repeats(self):
        for framework in ("langgraph", "pydantic_ai", "openai_agents"):
            with self.subTest(framework):
                world = self.revived(framework, "call")
                self.assertEqual((world.duplicates(), world.missing()), (0, 0))
                self.assertEqual(world.state(), CORRECT)


if __name__ == "__main__":
    unittest.main()
