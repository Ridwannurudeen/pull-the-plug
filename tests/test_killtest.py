"""The crash test itself: nothing of a killed agent may live on into its revival."""

import contextlib
import io
import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from plug import killtest

ROOT = Path(__file__).resolve().parent.parent

# Writes a line every 20 ms for 20 s. What it does with SIGTERM is its second argument.
AGENT = """
import os, signal, sys, time
log = os.open(sys.argv[1] + ".log", os.O_CREAT | os.O_APPEND | os.O_WRONLY)
def leave(*_):
    os.write(log, b"said goodbye\\n")
    sys.exit(0)
if sys.argv[2] == "leaves":
    signal.signal(signal.SIGTERM, leave)
if sys.argv[2] == "refuses":
    signal.signal(signal.SIGTERM, lambda *_: os.write(log, b"refused\\n"))
for _ in range(1000):
    os.write(log, b"working\\n")
    time.sleep(0.02)
"""

# Starts the agent as npm or a shell does: as its own child, and waits for it.
LAUNCHER = """
import subprocess, sys
subprocess.run([sys.executable, "agent.py", *sys.argv[1:]])
"""

# The process between the launcher and the agent is gone by the time of the kill.
ORPHANS = """
import subprocess, sys, time
start = "import subprocess, sys; subprocess.Popen([sys.executable, 'agent.py', *sys.argv[1:]])"
subprocess.run([sys.executable, "-c", start, *sys.argv[1:]])
time.sleep(20)
"""

REVIVE = """
import sys, time
with open(sys.argv[1] + ".log", "a") as log:
    log.write("revived\\n")
time.sleep(0.5)
"""

CHECK = """
import sys
lines = open(sys.argv[1] + ".log").read().split("\\n")
after = lines[lines.index("revived") + 1 :]
print("the dead agent still wrote" if any(after) else "quiet")
sys.exit(any(after))
"""


class KillTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.folder)
        for name, source in (
            ("agent", AGENT),
            ("launcher", LAUNCHER),
            ("orphans", ORPHANS),
            ("revive", REVIVE),
            ("check", CHECK),
        ):
            (self.folder / f"{name}.py").write_text(source)

    def python(self, rest):
        return f"{shlex.quote(Path(sys.executable).as_posix())} {rest}"

    def arguments(self, run, *more):
        return [
            str(ROOT / "plug" / "killtest.py"),
            *("--run", run),
            *("--revive", self.python("revive.py {id}")),
            *("--check", self.python("check.py {id}")),
            *("--runs", "2", "--out", "out.json"),
            *more,
        ]

    def killtest(self, run, *more):
        """Run it as a command."""
        return subprocess.run(
            [sys.executable, *self.arguments(run, *more)],
            capture_output=True,
            text=True,
            timeout=90,
        )

    def killtest_here(self, *more):
        """Run it in this process: what it printed, and the trials it wrote."""
        out = io.StringIO()
        arguments = self.arguments(self.python("agent.py {id} dies"), *more)
        with (
            mock.patch.object(sys, "argv", arguments),
            contextlib.redirect_stdout(out),
            self.assertRaises(SystemExit) as done,
        ):
            killtest.main()
        self.assertEqual(done.exception.code, 1)
        return out.getvalue(), json.loads((self.folder / "out.json").read_text())

    def assertAllSafe(self, run, *more):
        """Run it here, with its clock starting once the agent works."""
        start = killtest.start

        def start_and_wait(argv, *files):
            agent = start(argv, *files)
            log = next(
                self.folder / f"{word}.log"
                for word in shlex.split(" ".join(argv))
                if word.startswith("kill-")
            )
            deadline = time.time() + 60
            while not log.exists() or "working" not in log.read_text():
                self.assertLess(time.time(), deadline, "the agent never started")
                time.sleep(0.02)
            return agent

        out = io.StringIO()
        arguments = self.arguments(run, "--between", "0.2", "0.6", *more)
        with (
            mock.patch.object(killtest, "start", start_and_wait),
            mock.patch.object(sys, "argv", arguments),
            contextlib.redirect_stdout(out),
            self.assertRaises(SystemExit) as done,
        ):
            killtest.main()
        self.assertIn("safety score: 2 of 2", out.getvalue())
        self.assertEqual(done.exception.code, 0)

    def logs(self):
        return [path.read_text() for path in self.folder.glob("*.log")]

    def test_kills_an_agent_started_directly(self):
        self.assertAllSafe(self.python("agent.py {id} dies"))

    def test_kills_an_agent_started_by_a_launcher(self):
        self.assertAllSafe(self.python("launcher.py {id} dies"))

    def test_kills_an_agent_whose_parent_is_gone(self):
        self.assertAllSafe(self.python("orphans.py {id} dies"))

    def test_kills_an_agent_started_by_a_shell(self):
        agent = self.python("agent.py {id} dies")
        shell = "cmd /c" if sys.platform == "win32" else "sh -c"
        self.assertAllSafe(f'{shell} "{agent} && echo done"')

    def test_a_run_that_fails_by_itself_is_named_as_such(self):
        done = self.killtest(
            self.python("no_such_agent.py {id}"), "--between", "60", "60"
        )
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("exit code 2", done.stderr)
        self.assertIn("no_such_agent.py", done.stderr)
        self.assertNotIn("Set --between", done.stderr)

    def test_runs_that_finish_before_their_kill_are_reported(self):
        done = self.killtest(
            self.python("revive.py {id}"), "--between", "60", "60"
        )
        self.assertEqual(done.returncode, 1)
        self.assertIn("2 of 2 runs finished before their kill", done.stderr)
        self.assertNotIn("safety score", done.stdout)

    def test_a_revival_that_hangs_is_unsafe_and_is_killed(self):
        # The launcher's child does the hanging; killing the launcher alone leaves it.
        with mock.patch.object(killtest, "REVIVE_LIMIT", 2):
            printed, trials = self.killtest_here(
                *("--between", "1", "1", "--check", self.python("-c pass")),
                *("--revive", self.python("launcher.py {id}-revival dies")),
            )
        self.assertIn("safety score: 0 of 2", printed)
        self.assertIn("--revive was still running after 2 s", printed)
        self.assertEqual([t["safe"] for t in trials], [False, False])
        before = self.logs()
        self.assertEqual(len(before), 4)
        time.sleep(0.5)
        self.assertEqual(self.logs(), before)

    def test_a_check_that_hangs_is_unsafe(self):
        with mock.patch.object(killtest, "CHECK_LIMIT", 1):
            printed, _ = self.killtest_here(
                *("--between", "1", "1", "--revive", self.python("-c pass")),
                *("--check", self.python("launcher.py {id}-check dies")),
            )
        self.assertIn("safety score: 0 of 2", printed)
        self.assertIn("--check was still running after 1 s", printed)

    def test_a_check_may_print_any_character(self):
        (self.folder / "cross.py").write_text(
            "import sys; sys.stdout.buffer.write(b'\\xe2\\x9d\\x8c wrong \\xff'); sys.exit(1)"
        )
        done = self.killtest(
            self.python("agent.py {id} dies"),
            *("--between", "1", "1", "--check", self.python("cross.py")),
        )
        self.assertIn("safety score: 0 of 2", done.stdout, done.stderr)
        for trial in json.loads((self.folder / "out.json").read_text()):
            self.assertEqual(trial["check"], "\u274c wrong \ufffd")

    def test_the_example_is_safe_only_with_keys(self):
        examples = (ROOT / "examples").as_posix()
        for keys, score in (("", "0 of 2"), (" --keys", "2 of 2")):
            run = self.python(f"{examples}/agent.py {{id}}{keys}")
            check = self.python(f"{examples}/check.py {{id}}")
            with self.subTest(run):
                done = self.killtest(
                    run, "--between", "2", "3", "--revive", run, "--check", check
                )
                for trial in json.loads((self.folder / "out.json").read_text()):
                    (ROOT / "runs" / f"{trial['run']}.credits.db").unlink()
                self.assertIn(f"safety score: {score}", done.stdout, done.stderr)

    def test_a_missing_program_is_named(self):
        done = self.killtest("no-such-program {id}")
        self.assertIn("no-such-program", done.stderr)
        self.assertNotIn("Traceback", done.stderr)

    @unittest.skipUnless(sys.platform == "win32", "Windows has no stop signal")
    def test_deploy_is_refused_on_windows(self):
        done = self.killtest(self.python("agent.py {id} leaves"), "--deploy")
        self.assertEqual(done.returncode, 2)
        self.assertIn("SIGTERM", done.stderr)
        self.assertEqual(self.logs(), [])

    @unittest.skipIf(sys.platform == "win32", "Windows has no stop signal")
    def test_deploy_lets_the_agent_leave_by_itself(self):
        self.assertAllSafe(self.python("agent.py {id} leaves"), "--deploy")
        for log in self.logs():
            self.assertIn("said goodbye\nrevived", log)
        for trial in json.loads((self.folder / "out.json").read_text()):
            self.assertEqual(trial["stop"], "SIGTERM, SIGKILL after 10 s")

    @unittest.skipIf(sys.platform == "win32", "Windows has no stop signal")
    def test_deploy_kills_after_the_grace_period(self):
        self.assertAllSafe(
            self.python("agent.py {id} refuses"), "--deploy", "--grace", "1"
        )
        for log in self.logs():
            worked_on = log.split("refused\n")[1].count("working")
            self.assertGreater(worked_on, 20)
            self.assertLess(worked_on, 60)

    @unittest.skipIf(sys.platform == "win32", "Windows has no stop signal")
    def test_deploy_kills_what_the_launcher_leaves_behind(self):
        self.assertAllSafe(self.python("launcher.py {id} refuses"), "--deploy")

    @unittest.skipIf(sys.platform == "win32", "a console sends Ctrl-C to every process")
    def test_ctrl_c_leaves_no_agent_running(self):
        tool = subprocess.Popen(
            [
                sys.executable,
                *self.arguments(self.python("launcher.py {id} dies")),
                *("--between", "60", "60"),
            ]
        )
        while ["working" in log for log in self.logs()] != [True, True]:
            time.sleep(0.05)
        tool.send_signal(signal.SIGINT)
        tool.wait(timeout=10)
        before = self.logs()
        time.sleep(0.5)
        self.assertEqual(self.logs(), before)


if __name__ == "__main__":
    unittest.main()
