from contextlib import closing, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock

from scripts import probe_interaction as probe
from wechat2dot.sync.store import NativeStore
from wechat2dot.sync.probes import GrowthSamples
from wechat2dot.platform import private_directory, safe_open


class InteractionProbe(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.now = 1800000000
        self.s = NativeStore(self.root / "state", clock=lambda: self.now)
        self.addCleanup(self.s.close)

    def prepare(self):
        self.s.import_binding(
            {
                "id": "wx",
                "owner": "owner",
                "token": "private-token",
                "base_url": "https://ilinkai.weixin.qq.com",
            }
        )
        self.s.set_enabled(True)
        self.s.ingest(
            "wx",
            [
                dict(
                    source_id="one",
                    peer="owner",
                    text="private-message",
                    created_at=self.now,
                    context_token="secret-context",
                )
            ],
            "cursor",
        )
        self.s.put("probe_runtime_tick", self.now)

    def test_probe_uses_receipt_and_server_clock_without_extending_window(self):
        self.prepare()
        self.s.put("dot_clock_offset", 42)
        with closing(probe._open(self.root, True)) as db:
            db.execute("UPDATE notification_routes SET created_at=?", (self.now - 600 + probe.PROBE_TTL + 42,))
            with self.assertRaises(probe.Unavailable):
                probe.enqueue(db, self.now)
            db.execute("UPDATE notification_routes SET created_at=?", (self.now + 42,))
            self.assertTrue(probe.enqueue(db, self.now))

    def test_read_only_aggregates_and_does_not_open_worker(self):
        self.prepare()
        self.s.put(
            "probe_heartbeat",
            {"count": 4, "fields": ["typing", "SECRET"], "interval_seconds": 4},
        )
        self.s.event("typing_rate_limited")
        with closing(probe._open(self.root, False)) as db:
            result = probe.observe(db, self.now)
            self.assertEqual(result["P2"]["inbound"], 1)
            self.assertEqual(result["P3"]["typing_rate_limited"], 1)
            self.assertEqual(result["P5"]["fields"], ["typing"])
            self.assertNotIn("private", json.dumps(result))
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("UPDATE native_meta SET v='null'")

    def test_missing_or_old_database_never_migrated(self):
        missing = self.root / "missing"
        for flags in ([], ["--send"]):
            output = StringIO()
            with redirect_stdout(output):
                self.assertEqual(probe.main(["--home", str(missing), *flags]), 2)
            self.assertFalse(missing.exists())
        old = private_directory(self.root / "old" / "state")
        path = old / "bridge.sqlite3"
        os.close(safe_open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR))
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE native_meta(k,v)")
        before = path.read_bytes()
        with self.assertRaises(probe.Unavailable):
            probe._open(old.parent, True)
        self.assertEqual(path.read_bytes(), before)

    def test_opt_in_freshness_and_backlog_gates(self):
        self.prepare()
        with closing(probe._open(self.root, True)) as db:
            for key, value in [
                ("paused", True),
                ("wx_retry", self.now + 30),
                ("closed_context", True),
                ("probe_runtime_tick", self.now - 40),
            ]:
                self.s.put(key, value)
                with self.assertRaises(probe.Unavailable):
                    probe.enqueue(db, self.now)
                self.s.put(key, self.now if key == "probe_runtime_tick" else 0)
            mid = probe.enqueue(db, self.now)
            with self.assertRaises(probe.Unavailable):
                probe.enqueue(db, self.now)
            self.assertEqual(
                db.execute(
                    "SELECT state FROM native_out WHERE id=?", (mid,)
                ).fetchone(),
                ("queued",),
            )
            self.assertEqual(
                db.execute("SELECT count(*) FROM native_delivery").fetchone(), (0,)
            )

    def test_growth_requires_an_extended_nonempty_matching_prefix(self):
        tracker = GrowthSamples()
        s = Mock()
        for text in ("", "尝试", "替换", "替换完成", "替换完成"):
            tracker.observe(s, "m", text, True)
        codes = [call.args for call in s.event.call_args_list]
        self.assertEqual(codes.count(("probe_body_growth",)), 1)
        self.assertEqual(codes.count(("probe_stream_growth",)), 1)
        for i in range(100):
            tracker.observe(s, i, "例子", False)
        self.assertEqual(len(tracker.pending), 64)
        self.assertFalse(any("例子" in repr(v) for v in tracker.pending.values()))
