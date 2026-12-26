"""The shop as a service: the same answers over the network as on disk."""

import os
import socket
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from plug import shop


class ShopTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)  # sqlite on Windows
        self.addCleanup(folder.cleanup)
        patched = mock.patch.object(shop, "RUNS", Path(folder.name))
        patched.start()
        self.addCleanup(patched.stop)
        environment = mock.patch.dict(os.environ, {"PLUG_SHOP_TOKEN": "test-token"})
        environment.start()
        self.addCleanup(environment.stop)
        server = ThreadingHTTPServer(("127.0.0.1", 0), shop.Handler)
        server.RequestHandlerClass.log_message = lambda *args: None
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_address[1]}"

    def test_a_key_acts_once_and_the_record_shows_it(self):
        landed = []
        world = shop.RemoteWorld(self.url, "r1", committed=lambda: landed.append(True))
        path = {"path": "scripts/restock.sql"}
        first = world.call("run_script", path, "abc")
        self.assertEqual(world.call("run_script", path, "abc"), first)
        self.assertEqual(len(landed), 1)
        self.assertEqual((world.lookup("abc"), world.latest_key()), (first, "abc"))
        self.assertEqual(world.state()["lamp stock"], 30)
        self.assertEqual((len(world.effects()), world.duplicates()), (1, 0))

    def test_a_run_the_shop_has_not_seen_is_empty_and_reading_does_not_create_it(self):
        world = shop.RemoteWorld(self.url, "new")
        self.assertIsNone(world.latest_key())
        self.assertEqual(world.state()["lamp stock"], 10)
        self.assertEqual(list(shop.RUNS.iterdir()), [])

    def test_a_read_does_not_wait_for_a_write(self):
        world = shop.RemoteWorld(self.url, "busy")
        world.call("read_plan", {})
        writer = sqlite3.connect(shop.RUNS / "busy.db")
        self.addCleanup(writer.close)
        writer.execute("BEGIN IMMEDIATE")
        with urllib.request.urlopen(f"{self.url}/run/busy.json", timeout=5) as answer:
            self.assertEqual(answer.status, 200)

    def test_an_idle_connection_is_closed(self):
        with mock.patch.object(shop.Handler, "timeout", 0.2):
            port = int(self.url.rsplit(":", 1)[1])
            with socket.create_connection(("127.0.0.1", port), timeout=5) as idle:
                self.assertEqual(idle.recv(1), b"")

    def test_an_unknown_script_is_an_error_the_model_can_read(self):
        world = shop.RemoteWorld(self.url, "r1")
        with self.assertRaisesRegex(ValueError, "no such script"):
            world.call("run_script", {"path": "nope"})

    def test_only_the_token_holder_can_act(self):
        request = urllib.request.Request(
            f"{self.url}/run/r1/call",
            b'{"name": "read_plan", "args": {}, "key": null}',
            {"X-Shop-Token": "a guess"},
        )
        with self.assertRaises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(request, timeout=10)
        self.assertEqual(refused.exception.code, 403)


if __name__ == "__main__":
    unittest.main()
