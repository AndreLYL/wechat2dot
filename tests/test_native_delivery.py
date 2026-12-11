"""Native delivery and incident state machines at the iLink/room boundaries."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from wechat2dot.dot.client import Binding
from wechat2dot.status import exit_code, render
from wechat2dot.sync import alerts, delivery, latency
from wechat2dot.sync.incoming import Incoming
from wechat2dot.sync.room import RoomReader
from wechat2dot.sync.store import NativeStore
from wechat2dot.weixin import Outgoing
from wechat_dot_bridge.transport import WeixinWorker

B = Binding("account", "dot", "room", ("agent",), ("human",), "DOT")


class NativeDelivery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.now = 1800000000
        self.s = NativeStore(
            Path(root.name).resolve() / "state", clock=lambda: self.now
        )
        self.addCleanup(self.s.close)
        self.s.import_binding(
            dict(
                id="wx",
                owner="me",
                token="test",
                base_url="https://ilinkai.weixin.qq.com",
            )
        )
        self.s.set_enabled(True)
        self.s.pin(B)
        self.s.ingest(
            "wx",
            [
                dict(
                    source_id="one",
                    peer="me",
                    text="/ping",
                    created_at=self.now,
                    context_token="context",
                )
            ],
            "cursor",
        )
        self.client = Mock()
        self.client.clock = lambda: self.now
        self.out = Outgoing(self.s, None, B, client=self.client)

    def enqueue(self):
        return self.s.enqueue("reply", 0, self.now, "text", "hello")

    def poll(self, **fields):
        self.client.poll.return_value = {
            "msgs": [dict(message_type=2, **fields)],
            "get_updates_buf": "next",
        }
        worker = WeixinWorker(self.s, self.client)
        self.assertTrue(worker.poll_once())
        self.assertEqual(worker.poll_added, 0)

    async def test_explicit_receipt_and_echo_by_server_id(self):
        key = self.enqueue()
        self.client.send.return_value = {"ret": 0, "message_id": 17}
        await self.out.tick()
        self.assertEqual(self.s.status()["outbox"], {"accepted": 1})
        self.poll(message_id="17", to_user_id="other")
        self.poll(message_id="17", from_user_id="other")
        self.poll(message_id="17", client_id="wrong")
        self.assertIsNone(
            self.s.db.execute("SELECT echo_at FROM native_delivery").fetchone()[0]
        )
        self.poll(message_id="17", to_user_id="me")
        self.assertEqual(
            tuple(
                self.s.db.execute(
                    "SELECT out_id,echo_at FROM native_delivery"
                ).fetchone()
            ),
            (key, self.now),
        )

    async def test_empty_receipt_late_echo_no_queue_and_no_resend(self):
        key = self.enqueue()
        self.client.send.return_value = {}
        await self.out.tick()
        self.assertIn("可能未送达", render(self.s.status()))
        self.s.recover()
        self.assertFalse(await self.out.tick())
        self.now += 120
        self.poll(client_id=key, message_id="new")
        self.poll(client_id=key)
        self.assertEqual(self.s.status()["outbox"], {"accepted": 1})
        self.assertEqual(
            self.s.db.execute("SELECT count(*) FROM messages").fetchone()[0], 1
        )
        self.client.send.assert_called_once()

    async def test_empty_success_code_times_out_once_without_resend(self):
        key = self.enqueue()
        self.client.send.return_value = {"ret": 0}
        await self.out.tick()
        self.now += 121
        delivery.expire(self.s)
        delivery.expire(self.s)
        self.poll(client_id=key)
        self.assertEqual(self.s.status()["outbox"], {"uncertain": 1})
        self.assertEqual(self.s.history()["no_echo"], 1)
        self.assertFalse(await self.out.tick())

    async def test_server_only_echo_arrives_before_http_id(self):
        self.enqueue()

        def send(binding, reply):
            self.s.observe_echoes(
                binding, [dict(message_type=2, message_id="server-first")]
            )
            return {"message_id": "server-first"}

        self.client.send.side_effect = send
        await self.out.tick()
        self.assertEqual(
            tuple(
                self.s.db.execute(
                    "SELECT message_id,echo_at FROM native_delivery"
                ).fetchone()
            ),
            ("server-first", self.now),
        )
        self.assertEqual(
            self.s.db.execute("SELECT count(*) FROM native_pending_echo").fetchone()[0],
            0,
        )

    async def test_echo_arrives_during_send(self):
        key = self.enqueue()

        def send(binding, reply):
            self.s.observe_echoes(
                binding, [dict(message_type=2, client_id=key, message_id="early")]
            )
            return {}

        self.client.send.side_effect = send
        await self.out.tick()
        self.assertEqual(self.s.status()["outbox"], {"accepted": 1})
        self.assertEqual(
            self.s.db.execute("SELECT message_id FROM native_delivery").fetchone()[0],
            "early",
        )

    async def test_debug_and_latency_are_driven_by_real_transitions(self):
        inbox = Incoming(self.s, None, B, 86400)
        self.assertTrue(await inbox.command("command-test", "/debug"))
        self.client.send.return_value = {"message_id": "debug-ack"}
        await self.out.tick()
        self.now += 2
        client = Mock(clock_offset=10.0)
        item = dict(
            id="r",
            account_user_id="agent",
            created_at=self.now + 9,
            updated_at=self.now + 9.2,
            content={"text": "hello"},
        )
        reader = RoomReader(self.s, client, B)
        with self.s._transaction():
            reader.observe(item, item["created_at"], self.now)
        self.now += 0.25
        self.client.send.return_value = {"message_id": "m1"}
        await self.out.tick()
        self.assertIn("完成 → 冻结", self.client.send.call_args.args[1]["text"])
        report = latency.report(self.s.db)
        self.assertEqual(report["done_to_first_accepted"]["p50"], 0.25)
        self.assertEqual(report["created_to_seen"]["p50"], 1)
        self.assertEqual(
            self.s.db.execute("SELECT parts FROM native_latency").fetchone()[0], 1
        )
        self.assertIn("p95", latency.describe(report))

    def test_incident_debounce_hourly_repeat_and_single_recovery(self):
        self.assertFalse(alerts.update(self.s, "wx_poll", True))
        self.now += 599
        self.assertFalse(alerts.update(self.s, "wx_poll", True))
        self.assertFalse(alerts.update(self.s, "wx_poll", False))
        self.assertFalse(alerts.update(self.s, "wx_poll", True))
        self.now += 600
        self.assertTrue(alerts.update(self.s, "wx_poll", True))
        self.now += 3599
        self.assertFalse(alerts.update(self.s, "wx_poll", True))
        self.now += 1
        self.assertTrue(alerts.update(self.s, "wx_poll", True))
        self.assertTrue(alerts.update(self.s, "wx_poll", False))
        self.assertFalse(alerts.update(self.s, "wx_poll", False))
        for kind in ("dot_login", "wx_login"):
            self.assertTrue(alerts.update(self.s, kind, True))
            self.assertFalse(alerts.update(self.s, kind, True))
            self.assertTrue(alerts.update(self.s, kind, False))
        for issues, code in [([], 0), (["waiting_context"], 1), (["auth_required"], 2)]:
            self.assertEqual(exit_code(dict(healthy=not issues, issues=issues)), code)
