"""Official-mode hot path, isolated loopback and redacted timing summaries."""

import base64
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import anyio

from wechat2dot.migrate import source_fingerprint
from wechat_dot_bridge.cli import _run_runtime, main
from wechat_dot_bridge.errors import BridgeError
from wechat_dot_bridge.events import Events
from wechat_dot_bridge.mcp import MCPServer
from wechat_dot_bridge.net_transport import reset_cancellation
from wechat_dot_bridge.sdk_adapter import SDKAdapter
from wechat_dot_bridge.store import Store
from wechat_dot_bridge.timing import record, report
from wechat_dot_bridge.transport import WeixinWorker, _normalize_message


class OfficialLatencyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name) / "state"
        self.now = 1234567.0
        self.store = Store(self.directory, clock=lambda: self.now)
        self.store.import_binding(dict(id="bot", owner="owner", token="PRIVATE_TOKEN",
                                       base_url="https://ilinkai.weixin.qq.com"))
        self.store.set_enabled(True)
        self.calls = []
        self.raw = dict(message_id=5, message_type=1, message_state=2, from_user_id="owner",
                        context_token="PRIVATE_CONTEXT", item_list=[dict(type=1, text_item={"text": "/w2d-speed"})])

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def subscribe(self):
        def post(url, body, headers):
            doc = json.loads(body)
            if doc.get("type") == "verification":
                return 200, json.dumps({"challenge": doc["challenge"]}).encode()
            self.calls.append(doc["data"])
            return 204, b""

        events = Events(self.store, ["callback.example.com"], post, clock=lambda: self.now)
        events.subscribe({"name": "weixin.message", "arguments": {}, "delivery": {
            "mode": "webhook", "url": "https://callback.example.com/fixture",
            "secret": "whsec_" + base64.b64encode(b"offline-key" * 3).decode()}})
        return events

    def normalize(self, **fields):
        return _normalize_message({**self.raw, **fields}, self.store.get_binding(), self.now)

    def text(self, identifier=1):
        return self.normalize(message_id=identifier, item_list=[dict(type=1, text_item={"text": "PRIVATE_INPUT"})])

    def ingest(self, *items):
        return self.store.ingest("bot", list(items), "cursor")

    def accept(self, outcome="accepted"):
        reply = self.store.claim_send()
        self.assertIsNotNone(reply)
        self.store.finish_send(reply["message_id"], outcome, reply_id=reply["reply_id"])
        return reply

    def test_only_explicit_owner_plain_text_can_enter_probe(self):
        self.assertIsNone(self.normalize(from_user_id="other"))
        self.assertIsNone(self.normalize(group_id="group"))
        item = self.raw["item_list"][0]
        for items in ([dict(type=3, voice_item={"text": "/w2d-speed"})],
                      [dict(item, ref_msg={})], [dict(item, ref_msg={"svr_id": "7"})],
                      [item, {"type": 1}], [dict(item, image_item={"media": {}})],
                      [dict(type=1, text_item={"text": " /w2d-speed"})]):
            with self.subTest(items=items):
                self.assertNotIn("local_speed_probe", self.normalize(item_list=items))
        native = _normalize_message(self.raw, self.store.get_binding(), self.now, native_messages=True)
        self.assertNotIn("local_speed_probe", native)
        # A received piece of text alone is never sufficient.
        self.ingest(native)
        self.assertEqual(len(self.store.list_pending()), 1)
        self.assertIsNone(self.store.claim_send())

    def test_loopback_is_durable_atomic_and_does_not_consume_neighbor(self):
        events = self.subscribe()
        probe = self.normalize()
        with self.assertRaisesRegex(BridgeError, "owner_identity_mismatch"):
            self.ingest(probe, dict(self.text(), peer="other"))
        self.assertIsNone(self.store.claim_send())
        self.assertEqual(report(self.store, summary=True)["messages"], 0)
        self.assertEqual(self.ingest(probe, self.text(), probe), 2)
        pending = self.store.list_pending()
        self.assertEqual(len(pending), 1)
        self.assertTrue(events.deliver_once())
        self.assertFalse(events.deliver_once())
        self.assertEqual(self.calls, [{"message_id": pending[0]["message_id"]}])
        self.assertEqual(self.ingest(probe), 0)
        self.now += .2
        self.assertIn("未调用 DOT", self.accept()["text"])
        self.store.close()
        self.store = Store(self.directory, clock=lambda: self.now)
        self.assertEqual(self.ingest(probe), 0)
        self.assertIsNone(self.store.claim_send())
        self.assertEqual(self.store.list_pending(), pending)
        result = report(self.store, summary=True)
        self.assertEqual(result["groups"]["local_probe"]["final_within_3s"], 1)
        self.assertEqual(result["groups"]["text"]["final_within_3s"], 0)

    def test_saturation_never_routes_probe_or_blocks_next_context(self):
        events = self.subscribe()
        with patch("wechat_dot_bridge.store.MAX_QUEUED_REPLIES", 0):
            self.assertEqual(self.ingest(self.normalize()), 1)
        self.assertFalse(events.deliver_once())
        self.assertIsNone(self.store.claim_send())
        self.assertEqual(self.store.list_pending(), [])
        self.assertEqual(self.store.get_binding()["cursor"], "cursor")
        self.assertEqual(report(self.store, summary=True)["groups"]["local_probe"]["no_final_queued"], 1)

    def test_events_only_consider_unfinished_work_with_ready_media_including_quotes(self):
        events = self.subscribe()
        self.ingest(dict(self.text(1), attachments=[{"kind": "file", "name": "sample"}]),
                    dict(self.text(2), quotes=[{"source_id": "1"}]), self.text(3))
        first, linked, free = [m["message_id"] for m in self.store.list_pending()]
        self.assertEqual(len(self.store.attachment_metadata(linked)), 1)
        self.assertTrue(events.deliver_once())
        self.assertFalse(events.deliver_once())
        self.assertEqual(self.calls, [{"message_id": free}])
        attachment = self.store.next_attachment()
        self.assertFalse(events.deliver_once())
        self.store.finish_attachment(attachment["id"], b"bytes")
        self.assertTrue(events.deliver_once())
        self.assertTrue(events.deliver_once())
        self.assertEqual(self.calls, [{"message_id": m} for m in (free, first, linked)])
        self.assertEqual(report(self.store, summary=True)["groups"]["media"]["messages"], 2)

    def test_indexes_do_not_change_schema_version_or_data_fingerprint(self):
        self.ingest(self.text())
        signature = source_fingerprint(self.directory)
        version = self.store.db.execute("PRAGMA user_version").fetchone()[0]
        Events(self.store, recover_inflight=False)
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM sqlite_master WHERE name='event_open_work'").fetchone())
        Events(self.store)
        self.assertIsNotNone(self.store.db.execute("SELECT 1 FROM sqlite_master WHERE name='event_open_work'").fetchone())
        self.assertEqual(self.store.db.execute("PRAGMA user_version").fetchone()[0], version)
        self.assertEqual(source_fingerprint(self.directory), signature)

    def test_interim_reply_and_multipart_final_have_distinct_clocks(self):
        self.ingest(self.text())
        mid = self.store.list_pending()[0]["message_id"]
        record(self.store, mid, "event_start")
        record(self.store, mid, "event_result", outcome="retry", elapsed_ms=100)
        record(self.store, mid, "event_start", at=self.now + .2)
        record(self.store, mid, "event_result", at=self.now + .3, outcome="acknowledged", elapsed_ms=80)
        record(self.store, mid, "read_dispatch", at=self.now + .25)
        self.now += .5
        self.store.queue_reply(mid, "PRIVATE_PROGRESS", final=False)
        self.accept()
        self.now += 1
        self.store.queue_reply(mid, "x" * 4000)
        self.now += 1
        self.accept()
        phase = report(self.store)["messages"][0]["phase_ms"]
        self.assertEqual(phase["callback_http"], 80)
        self.assertEqual(phase["event_to_ack_including_retries"], 300)
        self.assertEqual(phase["receive_to_first_accept"], 500)
        self.assertEqual(phase["receive_to_final_first_accept"], 2500)
        self.assertIsNone(phase["receive_to_final_complete"])
        self.now += 2
        self.accept()
        result = report(self.store, summary=True)
        text = result["groups"]["text"]
        self.assertEqual(text["phase_ms"]["receive_to_final_complete"]["p95"], 4500)
        self.assertEqual(text["phase_ms"]["callback_to_dispatch"]["negative"], 1)
        self.assertEqual(text["final_within_3s"], 0)
        self.assertEqual(text["callback_retried"], 1)
        config = self.directory.parent / "bridge.json"
        config.write_text(json.dumps({"state_dir": str(self.directory), "lock_dir": str(self.directory.parent / "lock")}))
        out = StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(["--config", str(config), "latency", "--summary"]), 0)
        self.assertEqual(result, json.loads(out.getvalue()))
        for private in ("PRIVATE", mid, "dot_reply", "1234567", "timestamps", "message_id"):
            self.assertNotIn(private, out.getvalue())

    def test_online_build_and_pool_stats_are_separate_from_database_summary(self):
        stats = {"short_requests": 3, "short_reused": 2, "send_requests": 1, "send_reused": 1}
        build = {"version": "fixture", "code": "0123456789ab"}
        server = MCPServer(self.store, self.subscribe(), running_build=build, connection_stats=lambda: stats)
        result = server._call({"name": "get_weixin_status", "arguments": {}})["structuredContent"]
        self.assertEqual(result["running_build"], build)
        self.assertEqual(result["weixin_http"], stats)
        self.assertNotIn("PRIVATE", json.dumps(result))
        self.assertNotIn("running_build", report(self.store, summary=True))

    def test_sdk_final_dispatch_correlates_to_reply_and_ignores_replayed_tool_calls(self):
        self.ingest(self.text())
        mid = self.store.list_pending()[0]["message_id"]
        adapter = SDKAdapter(MCPServer(self.store, Events(self.store)))

        def call(name, **kwargs):
            result = adapter.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                     "params": {"name": name, "arguments": {"message_id": mid, **kwargs}}})
            self.assertFalse(result["result"]["isError"])

        call("read_weixin_message")
        self.now += .25
        call("reply_weixin_message", final=False, text="PRIVATE_PROGRESS")
        self.now += .5
        call("reply_weixin_message", final=True, text="PRIVATE_FINAL")
        self.now += .75
        call("reply_weixin_message", final=True, text="PRIVATE_FINAL")
        row = report(self.store)["messages"][0]
        self.assertEqual(row["phase_ms"]["read_complete_to_final_dispatch"], 750)
        self.assertEqual(row["phase_ms"]["final_dispatch_to_queue"], 0)
        self.assertGreaterEqual(row["phase_ms"]["final_dispatch_to_thread"], 0)
        self.assertNotIn("PRIVATE", json.dumps(row))
        self.assertEqual(self.store.get_status()["reply_status"], {"queued": 2})

    def test_uncertain_then_manual_resolution_does_not_fabricate_acceptance(self):
        self.ingest(self.text())
        self.store.queue_reply(self.store.list_pending()[0]["message_id"], "reply")
        self.now += .1
        reply = self.accept("uncertain")
        self.assertEqual(report(self.store, summary=True)["groups"]["text"]["final_uncertain"], 1)
        self.store.resolve_uncertain(reply["reply_id"], True)
        text = report(self.store, summary=True)["groups"]["text"]
        self.assertEqual(text["phase_ms"]["receive_to_final_complete"]["missing"], 1)
        self.assertEqual(text["final_within_3s"], 0)
        self.assertIsNone(self.store.claim_send())

    def test_post_commit_hook_does_not_delay_event_or_local_reply(self):
        reset_cancellation()
        self.addCleanup(reset_cancellation)
        events = self.subscribe()
        polling, ready, blocked, sent, release = [threading.Event() for _ in range(5)]

        def poll(binding):
            polling.set()
            ready.wait(2)
            return {"msgs": [self.raw, dict(self.raw, message_id=6,
                     item_list=[{"type": 1, "text_item": {"text": "regular"}}])], "get_updates_buf": "cursor"}

        def received(ids):
            blocked.set()
            release.wait(2)

        def send(binding, reply):
            sent.set()
            return {"message_id": 42}

        async def stdio(server):
            try:
                while not polling.is_set():
                    await anyio.sleep(.01)
                await anyio.sleep(.05)
                ready.set()
                with anyio.fail_after(.35):
                    while not (sent.is_set() and blocked.is_set() and self.calls):
                        await anyio.sleep(.01)
            finally:
                release.set()

        typing = SimpleNamespace(prewarm=lambda: None, tick=lambda: None, received=received, close=lambda: None)
        client = SimpleNamespace(poll=poll, send=send, cancel=lambda: None)
        worker = WeixinWorker(self.store, client)
        noop = SimpleNamespace(tick=lambda: False)
        with patch("wechat_dot_bridge.sdk_adapter.run_stdio", stdio):
            anyio.run(_run_runtime, self.store, MCPServer(self.store, events, typing), worker, events, noop, noop, typing)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.store.get_status()["reply_status"], {"accepted": 1})
