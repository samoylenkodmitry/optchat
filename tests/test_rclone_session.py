"""End-to-end tests use local directories only, with an empty rclone configuration."""

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from optchat.replica import RcloneExchange, make_exchange
from optchat.service import Service


class Fallback(unittest.TestCase):
    def test_cli_when_private_socket_unavailable(self):
        ex = make_exchange({"exchange": {"type": "rclone", "remote": "example:dir"}})
        self.addCleanup(ex.close)
        with patch.object(ex.session, "start", side_effect=OSError("unsupported")), \
                patch.object(ex, "_run", return_value=b"data") as command:
            self.assertEqual(ex.read("x"), b"data")
            command.assert_called_once_with("cat", "example:dir/x", missing_ok=True)
        self.assertIsNone(ex.session)

    def test_can_select_cli_explicitly(self):
        ex = make_exchange({"exchange": {"type": "rclone", "remote": "example:dir", "persistent": False}})
        self.assertIsNone(ex.session)


@unittest.skipUnless(shutil.which("rclone"), "rclone not installed")
class LocalRclone(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.remote = self.root / "shared folder"
        self.remote.mkdir()
        self.spec = {"type": "rclone", "remote": str(self.remote), "config": os.devnull}
        self.ex = make_exchange({"exchange": self.spec})
        self.addCleanup(self.ex.close)
        self.ex.dirs("machines")
        if not self.ex.session:
            self.skipTest("rclone does not support local socket mode")

    def test_same_size_replacement_and_process_reuse(self):
        proc = self.ex.session.proc
        sock = Path(self.ex.session.path)
        self.assertTrue(sock.is_socket())
        self.assertEqual(sock.parent.stat().st_mode & 0o777, 0o700)
        name = "machines/test-000000/heartbeat.json"
        self.assertIsNone(self.ex.read(name))
        for value in (b'{"seq":10}', b'{"seq":11}'):
            self.ex.write(name, value)
            self.assertEqual(self.ex.read(name), value)
            self.assertEqual((self.remote / name).read_bytes(), value)
        self.assertEqual(self.ex.dirs("machines"), ["test-000000"])
        self.assertEqual(self.ex.files("machines/test-000000"), ["heartbeat.json"])
        self.assertIs(self.ex.session.proc, proc)
        self.ex.delete(name)
        self.assertIsNone(self.ex.read(name))
        self.ex.close()
        self.assertIsNotNone(proc.poll())
        self.assertFalse(sock.exists())
        with self.assertRaises(OSError):
            self.ex.dirs("machines")

    def test_large_binary_and_helper_restart(self):
        data = bytes(range(256)) * 8200
        path = "machines/test-000000/messages/000000000000-000000000499.jsonl.gz"
        self.ex.write(path, data)
        old = self.ex.session.proc
        old.terminate()
        old.wait(timeout=4)
        self.assertEqual(self.ex.read(path), data)
        self.assertIsNot(self.ex.session.proc, old)

    def test_failed_publish_keeps_previous_value(self):
        name = "machines/test-000000/heartbeat.json"
        self.ex.write(name, b'{"seq":0}')
        with patch.object(self.ex.session, "_post", side_effect=OSError("move failed")):
            with self.assertRaises(OSError):
                self.ex.write(name, b'{"seq":1}')
        self.assertEqual(json.loads(self.ex.read(name)), {"seq": 0})

    def test_two_writers_and_the_old_client_agree(self):
        services = []
        for name in ("alpha", "beta"):
            svc = Service(self.root / name, config={"machine": name, "exchange": self.spec, "join_grace": 0})
            self.addCleanup(svc.close)
            services.append(svc)
        a, b = services
        for svc in (a, b, a):
            svc.replica.sync_once()
        a.call("append", {"event_id": "one", "kind": "user", "text": "hello"})
        for svc in (a, b, a, b):
            svc.replica.sync_once()
        self.assertEqual([r.text for r in b.store.root], ["hello"])
        peer = RcloneExchange(str(self.remote), config=os.devnull)
        name = f"machines/{a.replica.machine}/heartbeat.json"
        self.assertEqual(json.loads(peer.read(name))["seq"], 1)
        peer.write("test/old.json", b"another writer")
        self.assertEqual(self.ex.read("test/old.json"), b"another writer")
