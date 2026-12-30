"""Private Docker volumes share SQLite state between the worker and CLI."""
from contextlib import closing
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from wechat2dot.sync.store import NativeStore
from wechat_dot_bridge.errors import BridgeError


@unittest.skipUnless(os.name == "posix", "POSIX process-scoped SQLite locks")
class NativeVolumeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.state = self.home / "state"

    def test_status_process_preserves_live_workers_wal(self):
        # Match the service's simultaneous room reader and iLink connections.
        with closing(NativeStore(self.state)) as writer, closing(NativeStore(self.state)) as reader:
            writer.put("test_generation", 1)
            self.assertEqual(reader.get("test_generation"), 1)
            command = [sys.executable, "-m", "wechat2dot", "--home", str(self.home), "status", "--json"]
            status = subprocess.run(command, timeout=20, capture_output=True, text=True)
            self.assertIn(status.returncode, (0, 1, 2))
            self.assertEqual(json.loads(status.stdout)["mode"], "native")
            self.assertTrue((self.state / "bridge.sqlite3-wal").exists())
            writer.put("test_generation", 2)
            with closing(NativeStore(self.state)) as later:
                self.assertEqual(later.get("test_generation"), 2)
        with closing(NativeStore(self.state)) as reopened:
            self.assertEqual(reopened.get("test_generation"), 2)
            self.assertEqual(reopened.db.execute("PRAGMA quick_check").fetchone()[0], "ok")

    def test_existing_private_database_rejects_hardlinks(self):
        with closing(NativeStore(self.state)):
            pass
        os.link(self.state / "bridge.sqlite3", self.home / "alias")
        with self.assertRaisesRegex(BridgeError, "unsafe_database_file"):
            NativeStore(self.state)
