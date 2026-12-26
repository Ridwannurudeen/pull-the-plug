"""Local stand-in for Sentry: keeps every span, event and check-in the SDK actually sends.

python -m plug.sink --host 0.0.0.0 --port 9000    for agents on other machines

As a service it also answers Sentry's conversation API, and lists at /issues what Sentry
would have opened. It checks no token: use it for tests only.
"""

import argparse
import gzip
import json
import re
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SPANS = []
EVENTS = []  # errors and messages: what becomes an issue in Sentry
CHECKINS = []  # (time received, check-in), in order of arrival
REFUSE = []  # put anything here and sends are turned away
# Sentry's conversation API returns a fixed set of attributes and drops the rest, so the
# stand-in must too. These are the ones the SDK here can set.
RETURNED = (
    "gen_ai.agent.name",
    "gen_ai.conversation.id",
    "gen_ai.input.messages",
    "gen_ai.operation.name",
    "gen_ai.output.messages",
    "gen_ai.request.model",
    "gen_ai.response.model",
    "gen_ai.system_instructions",
    "gen_ai.tool.call.arguments",
    "gen_ai.tool.call.result",
    "gen_ai.tool.definitions",
    "gen_ai.tool.name",
    "gen_ai.usage.input_tokens",
    "gen_ai.usage.output_tokens",
    "gen_ai.usage.total_tokens",
)


def parse_envelope(body):
    position = body.index(b"\n") + 1  # skip the envelope header
    while position < len(body):
        end = body.index(b"\n", position)
        header = json.loads(body[position:end])
        position = end + 1
        if "length" in header:
            payload = body[position : position + header["length"]]
            position += header["length"] + 1
        else:
            end = body.find(b"\n", position)
            end = len(body) if end < 0 else end
            payload = body[position:end]
            position = end + 1
        if header["type"] == "event":
            EVENTS.append(json.loads(payload))
        if header["type"] == "check_in":
            CHECKINS.append((time.time(), json.loads(payload)))
        if header["type"] == "span":
            for item in json.loads(payload)["items"]:
                item["attributes"] = {
                    k: v["value"] for k, v in item.get("attributes", {}).items()
                }
                SPANS.append(item)


def cron_issues(now=None):
    """The issues Sentry's cron rules open for the check-ins of one monitor.

    After getsentry/sentry, src/sentry/monitors: a renewal moves the deadline, an overdue
    check-in cannot be reopened, one older than a finished check-in is not reported, and a
    successful check-in resolves what is open.
    """
    held = {}
    issues = []

    def fail(check_in, reason, at):
        if not any(
            other["added"] > check_in["added"] and other["status"] in ("ok", "error")
            for other in held.values()
        ):
            title = f"Cron failure: {check_in['slug']}"
            issues.append({"title": title, "reason": reason, "at": at, "open": True})

    for at, sent in [*CHECKINS, (now or time.time(), None)]:
        for check_in in held.values():
            if check_in["status"] == "in_progress" and check_in["deadline"] <= at:
                check_in["status"] = "timeout"
                fail(check_in, "A timeout check-in was detected", check_in["deadline"])
        if sent is None:
            return issues
        check_in = held.setdefault(
            sent["check_in_id"],
            {"added": at, "status": "in_progress", "slug": sent["monitor_slug"]},
        )
        if check_in["status"] != "in_progress":
            continue
        check_in["status"] = sent["status"]
        # Sentry counts from the start of the minute.
        check_in["deadline"] = at - at % 60 + 60 * sent["monitor_config"]["max_runtime"]
        if sent["status"] == "error":
            fail(check_in, "An error check-in was detected", at)
        elif sent["status"] == "ok":
            for issue in issues:
                issue["open"] = False


def title(event):
    """What Sentry would call the issue: an exception by its type, a message by its text."""
    if "exception" in event:
        last = event["exception"]["values"][-1]
        return f"{last['type']}: {last['value']}"
    return event["message"] if "message" in event else event["logentry"]["formatted"]


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        conversation = re.fullmatch(
            r"/api/0/organizations/[^/]+/agents/conversations/([^/]+)/", path
        )
        if conversation:
            answer = {"spans": stored(urllib.parse.unquote(conversation[1]))}
        elif path == "/issues":
            deaths = [
                {"title": title(e), "tags": e.get("tags", {})} for e in list(EVENTS)
            ]
            answer = {"deaths": deaths, "crons": cron_issues()}
        else:
            return self.send_error(404)
        body = json.dumps(answer).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        encoding = self.headers.get("Content-Encoding")
        if encoding == "gzip":
            body = gzip.decompress(body)
        elif encoding == "br":
            import brotli

            body = brotli.decompress(body)
        if not REFUSE:
            parse_envelope(body)
        self.send_response(503 if REFUSE else 200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


def scrubbed(value):
    """Sentry rewrites anything shaped like a card number (it passes the Luhn check)."""

    def luhn(match):
        digits = [int(d) for d in match[0]][::-1]
        total = sum(digits[::2]) + sum(sum(divmod(2 * d, 10)) for d in digits[1::2])
        return match[0] if total % 10 else "[creditcard]"

    return re.sub(r"\d{13,19}", luhn, value) if isinstance(value, str) else value


def stored(conversation_id):
    """The received spans of one conversation, shaped like those read back from Sentry."""
    return [
        {
            "span_id": s["span_id"],
            "trace": s["trace_id"],
            "precise.start_ts": s["start_timestamp"],
            "span.name": scrubbed(s["name"]),
            **{k: scrubbed(v) for k, v in s["attributes"].items() if k in RETURNED},
        }
        for s in list(SPANS)
        if s["attributes"].get("gen_ai.conversation.id") == conversation_id
    ]


def start():
    """Start the sink on a free port and return a DSN that points at it."""
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return f"http://public@127.0.0.1:{httpd.server_address[1]}/1"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9000)
    args = parser.parse_args()
    print(f"http://{args.host}:{args.port}/issues", flush=True)
    ThreadingHTTPServer((args.host, args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
