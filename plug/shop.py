"""The shop as its own service, so that pulling the agent's plug cannot touch it.

python -m plug.shop                                  on this computer only
python -m plug.shop --host 0.0.0.0 --port 8770       for an agent on another machine

Point the agent at it with PLUG_SHOP=http://that-machine:8770. Anyone who can reach it can
read a run's record, at /run/<id>. Only a caller with PLUG_SHOP_TOKEN can act, and a token
is required to listen beyond this computer. Traffic is plain HTTP: use a network you trust.
"""

import argparse
import hmac
import html
import json
import os
import re
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from plug.world import CORRECT, World

RUNS = Path(__file__).resolve().parent.parent / "runs" / "shop"
CREATING = threading.Lock()  # so that a read never meets a half-made database
ROUTE = re.compile(r"/run/([A-Za-z0-9_-]{1,80})(\.json|/call)?")


class RemoteWorld(World):
    """The same shop, over the network."""

    def __init__(self, url, run_id, committed=lambda: None):
        self.url = f"{url.rstrip('/')}/run/{urllib.parse.quote(run_id, safe='')}"
        self.committed = committed

    def _record(self):
        with urllib.request.urlopen(f"{self.url}.json", timeout=30) as response:
            return json.load(response)

    def call(self, name, args, key=None):
        request = urllib.request.Request(
            f"{self.url}/call",
            json.dumps({"name": name, "args": args, "key": key}).encode(),
            {"X-Shop-Token": os.environ.get("PLUG_SHOP_TOKEN", "")},
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                answer = json.load(response)
        except urllib.error.HTTPError as error:
            if error.code != 400:
                raise
            raise ValueError(json.load(error)["error"]) from None
        if answer["new"]:
            self.committed()
        return answer["result"]

    def lookup(self, key):
        return next(
            (row["result"] for row in self._record()["rows"] if row["key"] == key), None
        )

    def latest_key(self):
        keys = [row["key"] for row in self._record()["rows"] if row["key"]]
        return keys[-1] if keys else None

    def effects(self):
        return [
            (row["kind"], row["name"], row["detail"], row["at"])
            for row in self._record()["rows"]
        ]

    def state(self):
        return self._record()["database"]


def record(world):
    """Everything the shop will say about a run."""
    with world._connect() as db:
        rows = db.execute(
            "SELECT kind, name, detail, key, result, at FROM effects ORDER BY id"
        ).fetchall()
    fields = ("kind", "name", "detail", "key", "result", "at")
    return {"rows": [dict(zip(fields, r)) for r in rows], "database": world.state()}


def page(run_id, held):
    rows = "".join(
        "<tr><td>{}</td><td>{}</td><td>{}</td><td><code>{}</code></td></tr>".format(
            time.strftime("%H:%M:%S", time.localtime(row["at"])),
            row["kind"],
            html.escape(f"{row['name']} {row['detail']}".strip()),
            html.escape(row["key"] or "none"),
        )
        for row in held["rows"]
    )
    database = "".join(
        f"<tr><td>{name}</td><td>{value}</td><td>{CORRECT[name]}</td></tr>"
        for name, value in held["database"].items()
    )
    return (
        '<!doctype html><meta charset="utf-8"><meta http-equiv="refresh" content="2">'
        f"<title>Shop record {run_id}</title>"
        "<style>body{font:18px system-ui;margin:2rem}table{border-collapse:collapse;"
        "margin:1rem 0}td,th{border:1px solid #999;padding:.3rem .8rem;"
        "text-align:left}</style>"
        f"<h1>What the shop saw: {run_id}</h1>"
        f"<table><tr><th>Time</th><th>Action</th><th>What</th><th>Key</th></tr>{rows}"
        "</table><table><tr><th>Database</th><th>Now</th><th>After one whole run</th>"
        f"</tr>{database}</table>"
    )


class Handler(BaseHTTPRequestHandler):
    timeout = 10  # an idle connection must not hold its thread

    def _send(self, status, body, content_type="application/json"):
        body = body if isinstance(body, bytes) else body.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        route = ROUTE.fullmatch(self.path)
        if not route or route[2] == "/call":
            return self._send(404, "{}")
        run_id = route[1]
        path = RUNS / f"{run_id}.db"
        with CREATING:
            known = path.exists()
        if known:
            held = record(World(path, create=False))  # takes no write lock
        else:  # reading must not create a run
            with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
                held = record(World(Path(folder) / "new.db"))
        if route[2]:
            return self._send(200, json.dumps(held))
        self._send(200, page(run_id, held), "text/html; charset=utf-8")

    def do_POST(self):
        route = ROUTE.fullmatch(self.path)
        if not route or route[2] != "/call":
            return self._send(404, "{}")
        token = os.environ.get("PLUG_SHOP_TOKEN", "")
        given = self.headers.get("X-Shop-Token", "")
        # Without a token the shop listens here only: refuse browsers, which send Origin.
        if self.headers.get("Origin") or not hmac.compare_digest(
            given.encode(), token.encode()
        ):
            return self._send(403, "{}")
        asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        RUNS.mkdir(parents=True, exist_ok=True)
        acted = []
        with CREATING:
            world = World(RUNS / f"{route[1]}.db", committed=lambda: acted.append(True))
        try:
            result = world.call(asked["name"], asked["args"], asked["key"])
        except ValueError as error:
            return self._send(400, json.dumps({"error": str(error)}))
        self._send(200, json.dumps({"result": result, "new": bool(acted)}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8770)
    args = parser.parse_args()
    if args.host != "127.0.0.1" and not os.environ.get("PLUG_SHOP_TOKEN"):
        raise SystemExit("set PLUG_SHOP_TOKEN before listening beyond this computer")
    print(f"http://{args.host}:{args.port}/run/<id>", flush=True)
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
