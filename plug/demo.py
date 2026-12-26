"""The kill-button page: start the agent, pull the plug, watch it come back from Sentry.

python -m plug.demo --offline    then open http://127.0.0.1:8765
python -m plug.demo              the same, against Sentry and a real model

--offline needs no account and no key: a scripted model plays the agent, and a local
receiver stands in for Sentry, holding exactly the spans sent before the kill. Without
it, the settings are those of plug.revive. It listens on this computer only.
"""

import collections
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from plug import sink
from plug.coder import ROOT, path_for, world_for
from plug.world import CORRECT, PLANNED

PAGE = Path(__file__).with_name("demo.html")
PORT = 8765


def marked(effects):
    """Each action, flagged when it was done more often than the plan asks."""
    done = collections.Counter()
    rows = []
    for kind, name, detail, _ in effects:
        done[kind, name] += 1
        again = done[kind, name] > PLANNED[kind, name]
        rows.append({"kind": kind, "name": name, "detail": detail, "again": again})
    return rows


class Demo:
    """One run at a time: a process that can be killed, and the one that revives it."""

    def __init__(self):
        self.lock = threading.Lock()
        self.process = None
        self.run_id = None
        self.fix = False
        self.phase = "idle"
        self.killed_at = None
        self.back_at = None
        self.log = []
        self.offline = False

    def _spawn(self, module):
        process = subprocess.Popen(
            [sys.executable, "-u", "-m", module, "--run-id", self.run_id]
            + ["--arm", "intent-only" if self.fix else "stock"],
            cwd=ROOT,
            env=self._environment(module),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        threading.Thread(target=self._follow, args=(process,), daemon=True).start()
        return process

    def _environment(self, module):
        if not self.offline or module != "plug.revive":
            return None
        held = path_for(self.run_id, "spans")
        held.write_text(json.dumps(sink.stored(self.run_id)))
        return dict(os.environ, PLUG_SPANS=str(held))

    def _follow(self, process):
        for line in process.stdout:
            self.log = [*self.log, line.rstrip()][-12:]
        process.wait()
        with self.lock:
            # A killed process was replaced or marked "dead" by kill().
            if process is self.process and self.phase != "dead":
                self.phase = "done" if process.returncode == 0 else "failed"
                self.back_at = time.time()

    def start(self, fix):
        with self.lock:
            if self.phase in ("running", "reviving"):
                return
            self.run_id = f"demo-{time.strftime('%m%d-%H%M%S')}"
            self.fix, self.log = fix, []
            self.killed_at = self.back_at = None
            self.process = self._spawn("plug.coder")
            self.phase = "running"

    def kill(self):
        with self.lock:
            if self.phase not in ("running", "reviving"):
                return
            self.phase = "dead"
            self.killed_at, self.back_at = time.time(), None
            self.process.kill()

    def revive(self):
        with self.lock:
            if self.phase != "dead":
                return
            self.process = self._spawn("plug.revive")
            self.phase = "reviving"

    def state(self):
        effects = []
        duplicates = 0
        database = {}
        if self.run_id:
            world = world_for(self.run_id)
            effects = world.effects()
            duplicates = world.duplicates()
            database = world.state()
        return {
            "run": self.run_id,
            "offline": self.offline,
            "fix": self.fix,
            "phase": self.phase,
            "deadFor": (self.back_at or time.time()) - self.killed_at
            if self.killed_at
            else None,
            "effects": marked(effects),
            "duplicates": duplicates,
            "database": database,
            "correct": CORRECT,
            "log": self.log,
        }


demo = Demo()


class Handler(BaseHTTPRequestHandler):
    def _send(self, body, content_type):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        # Refuse other host names, so a web page cannot reach this through DNS tricks.
        if self.headers.get("Host") != f"127.0.0.1:{PORT}":
            self.send_error(403)
        elif self.path == "/":
            self._send(PAGE.read_bytes(), "text/html; charset=utf-8")
        elif self.path == "/state":
            self._send(json.dumps(demo.state()).encode(), "application/json")
        else:
            self.send_error(404)

    def do_POST(self):
        # The custom header cannot be set by another site's page without permission.
        actions = {
            "/start": lambda: demo.start(fix=False),
            "/start-fixed": lambda: demo.start(fix=True),
            "/kill": demo.kill,
            "/revive": demo.revive,
        }
        if self.headers.get("Host") != f"127.0.0.1:{PORT}" or not self.headers.get(
            "X-Demo"
        ):
            self.send_error(403)
        elif self.path in actions:
            actions[self.path]()
            self._send(b"{}", "application/json")
        else:
            self.send_error(404)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    if "--offline" in sys.argv:
        demo.offline = True
        os.environ.update(
            SENTRY_DSN=sink.start(), MODEL="scripted", SCRIPTED_SECONDS="1.5"
        )
    print(f"http://127.0.0.1:{PORT}")
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
