"""The stand-in's list of issues, for each kind of event the SDK sends."""

import json
import logging
import unittest
import urllib.request

import sentry_sdk
from sentry_sdk.integrations.logging import LoggingIntegration

from plug import sink


class IssuesTest(unittest.TestCase):
    def test_every_kind_of_event_has_a_title(self):
        dsn = sink.start()
        self.addCleanup(sentry_sdk.init)  # leave no client for the next test
        self.addCleanup(sink.EVENTS.clear)
        sink.EVENTS.clear()
        logs = LoggingIntegration(event_level=logging.ERROR)
        sentry_sdk.init(dsn=dsn, integrations=[logs])
        sentry_sdk.capture_message("the agent died", tags={"run": "r1"})
        sentry_sdk.capture_exception(ValueError("no such file"))
        logging.getLogger("shop").error("step %s failed", 3)
        sentry_sdk.flush()
        address = dsn.replace("public@", "").removesuffix("/1") + "/issues"
        with urllib.request.urlopen(address, timeout=10) as answer:
            deaths = json.load(answer)["deaths"]
        self.assertEqual(
            sorted(d["title"] for d in deaths),
            ["ValueError: no such file", "step 3 failed", "the agent died"],
        )
        self.assertIn({"title": "the agent died", "tags": {"run": "r1"}}, deaths)


if __name__ == "__main__":
    unittest.main()
