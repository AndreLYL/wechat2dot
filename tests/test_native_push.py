"""Native push accounting uses one durable reservation per WeChat bubble."""

import tempfile
import unittest
from pathlib import Path

from wechat2dot.sync.store import NativeStore
from wechat2dot.weixin import Outgoing
from wechat_dot_bridge.transport import TransientPreSendError


class PushTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name).resolve() / "state"
        self.now = 1800000000
        self.calls = []
        self.result = {"message_id": "accepted"}
        self.open()
        self.s.import_binding(
            dict(
                id="wx",
                owner="me",
                token="fixture",
                base_url="https://ilinkai.weixin.qq.com",
            )
        )
        self.s.set_enabled(True)
        self.owner("one")

    def open(self, budget=4):
        self.s = NativeStore(self.path, clock=lambda: self.now)
        self.addCleanup(self.s.close)
        self.out = Outgoing(self.s, None, None, client=self, push_budget=budget)

    def owner(self, key):
        self.s.ingest(
            "wx",
            [
                dict(
                    source_id=key,
                    peer="me",
                    text="ping",
                    created_at=self.now,
                    context_token="route-" + key,
                )
            ],
            key,
        )

    def send(self, binding, reply):
        self.calls.append(reply["text"])
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    def enqueue(self, name, age=0):
        return self.s.enqueue(name, 0, self.now - age, "text", name)

    async def drain(self):
        for _ in range(20):
            if not await self.out.tick():
                return
        self.fail("sender failed to idle")

    async def test_default_allows_more_than_four_then_honors_wechat_rejection(self):
        from wechat2dot.config import Config
        from wechat2dot.status import render
        from wechat2dot.weixin import NotificationDispatch

        self.assertIsNone(Config().validate().push_budget)
        self.out = Outgoing(self.s, None, None, client=self)
        self.now += 601
        for index in range(5):
            self.enqueue(f"push-{index}")
            self.now += 4
            await self.drain()
        self.s.configure_notifications(enabled=True)
        self.s.queue_notification("notice", "notice-key", self.now + 300)
        direct = NotificationDispatch(self.s, self)
        self.assertTrue(direct.tick())
        self.assertEqual(self.calls, [*(f"push-{i}" for i in range(5)), "notice"])
        self.assertIn("6（未设本地上限）", render(self.s.status()))
        self.result = {"ret": -2}
        self.enqueue("last")
        self.now += 4
        await self.drain()
        self.now += 120
        await self.drain()
        self.assertEqual(self.calls.count("last"), 1)
        self.assertEqual(self.s.status()["outbox"]["waiting_context"], 1)

    async def test_classify_and_merge(self):
        self.enqueue("old", age=1)
        self.now += 3
        await self.drain()
        self.assertEqual(self.s.status()["push_used"], 1)
        self.enqueue("reply")
        await self.drain()
        self.now += 601
        self.enqueue("first")
        await self.drain()
        self.now += 2
        self.enqueue("second")
        self.now += 1
        await self.drain()
        self.assertEqual(self.calls, ["old", "reply", "first\n\nsecond"])
        self.assertEqual(self.s.status()["push_used"], 2)
        self.assertEqual(self.s.status()["outbox"], {"accepted": 4})

    async def test_budget_summary_and_replay(self):
        self.now += 601
        for i in range(3):
            self.enqueue(str(i))
            self.now += 4
            await self.drain()
        self.enqueue("four")
        self.enqueue("five")
        await self.drain()
        self.assertEqual(self.calls[-1], "DOT 有 2 条新消息，回复任意内容即可收到。")
        self.enqueue("six")
        await self.drain()
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(self.s.status()["push_used"], 4)
        self.s.close()
        self.open()
        self.now += 1
        self.owner("new")
        await self.drain()
        self.assertCountEqual(self.calls[4:], ["four", "five", "six"])
        self.assertEqual(self.s.status()["push_used"], 4)
        self.now += 86400
        self.assertEqual(self.s.status()["push_used"], 0)

    async def test_rate_limit_and_reply_retry(self):
        self.now += 601
        self.result = {"ret": -2}
        self.enqueue("push")
        self.now += 3
        await self.drain()
        self.now += 100
        await self.drain()
        self.assertEqual(self.calls, ["push"])
        self.assertEqual(self.s.status()["outbox"], {"waiting_context": 1})
        self.assertEqual(self.s.status()["push_used"], 0)
        self.owner("recover")
        self.result = {"message_id": "ok"}
        await self.drain()
        self.result = {"ret": -2}
        self.enqueue("reply")
        await self.drain()
        self.assertEqual(self.s.status()["outbox"].get("queued"), 1)
        self.now += 31
        self.result = {"message_id": "ok"}
        await self.drain()
        self.assertEqual(self.calls[-2:], ["reply", "reply"])
        self.assertEqual(self.s.status()["push_used"], 0)

    async def test_group_unknown_survives_restart_and_confirmed_echo(self):
        self.now += 601
        self.enqueue("a")
        self.enqueue("b")
        self.now += 3
        self.result = {}
        await self.drain()
        self.assertEqual(self.s.status()["outbox"], {"uncertain": 2})
        self.s.close()
        self.open()
        self.s.recover()
        await self.drain()
        self.assertEqual(self.calls, ["a\n\nb"])
        # A1 reconciles the physical bubble, then the group trigger accepts every member.
        self.s.db.execute("UPDATE native_out SET state='accepted' WHERE source='a'")
        self.assertEqual(self.s.status()["outbox"], {"accepted": 2})
        self.assertEqual(self.s.status()["push_used"], 1)

    async def test_failed_prewrite_releases_group_reservation(self):
        self.now += 601
        self.enqueue("a")
        self.enqueue("b")
        self.now += 3
        self.result = TransientPreSendError("dns_rejected")
        await self.drain()
        self.assertEqual(self.s.status()["push_used"], 0)
        self.assertEqual(self.s.status()["outbox"], {"queued": 2})
        self.now += 2
        self.result = {"message_id": "ok"}
        await self.drain()
        self.assertEqual(self.calls, ["a\n\nb"] * 2)
        self.assertEqual(self.s.status()["push_used"], 1)

    async def test_direct_notification_shares_budget_and_remains_opt_in(self):
        from wechat2dot.weixin import NotificationDispatch

        self.s.configure_notifications(enabled=True)
        direct = NotificationDispatch(self.s, self)
        self.now += 601
        for i in range(3):
            self.enqueue(str(i))
            self.now += 4
            await self.drain()
        mid = self.s.queue_notification("private reminder", "direct", self.now + 300)[
            "notification_id"
        ]
        self.assertFalse(direct.tick())
        self.assertEqual(self.s.notification_status(mid)["status"], "context_required")
        self.s.configure_notifications(enabled=False)
        self.assertFalse(direct.tick())
        self.assertEqual(len(self.calls), 3)
        self.s.configure_notifications(enabled=True)
        self.assertTrue(direct.tick())
        self.assertIn("1 条新消息", self.calls[-1])
        self.assertEqual(self.s.status()["push_used"], 4)
        self.owner("fresh")
        self.assertTrue(direct.tick())
        self.assertEqual(self.calls[-1], "private reminder")
        self.assertEqual(self.s.notification_status(mid)["status"], "accepted")
        self.assertEqual(self.s.status()["push_used"], 4)

    async def test_empty_notification_receipt_waits_for_echo_without_retry(self):
        from wechat2dot.weixin import NotificationDispatch

        self.s.configure_notifications(enabled=True)
        self.now += 601
        mid = self.s.queue_notification("private", "one", self.now + 300)[
            "notification_id"
        ]
        self.result = {}
        direct = NotificationDispatch(self.s, self)
        self.assertTrue(direct.tick())
        self.assertEqual(self.s.notification_status(mid)["status"], "uncertain")
        self.assertFalse(direct.tick())
        self.s.observe_echoes(
            self.s.get_binding(),
            [dict(message_type=2, client_id=mid, message_id="wx-ack")],
        )
        self.assertEqual(self.s.notification_status(mid)["status"], "accepted")
        self.assertEqual(self.calls, ["private"])

    async def test_media_segments_count_individually_and_use_current_owner_window(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, Mock

        self.out.dot = SimpleNamespace(
            download_file=AsyncMock(return_value=(b"file", "clip.mp4", "video/mp4"))
        )
        self.out.b = SimpleNamespace(room_id="room", account_id="owner")
        self.out.client = Mock()
        self.out.client.send.return_value = {"message_id": "media-ok"}
        self.now += 601
        for i in range(3):
            self.s.enqueue(
                "album", i, self.now, "file", {"file_id": str(i), "name": "clip.mp4"}
            )
        await self.drain()
        self.assertEqual(self.s.status()["push_used"], 3)
        self.assertEqual(self.out.client.send.call_count, 3)
        self.assertEqual(self.s.status()["outbox"], {"accepted": 3})

    async def test_new_owner_message_reusing_token_reopens_limited_push(self):
        self.now += 601
        self.enqueue("held")
        self.now += 3
        self.result = {"ret": -2}
        await self.drain()
        self.now += 1
        self.s.ingest(
            "wx",
            [
                dict(
                    source_id="two",
                    peer="me",
                    text="hello",
                    created_at=self.now,
                    context_token="route-one",
                )
            ],
            "two",
        )
        self.result = {"message_id": "ok"}
        await self.drain()
        self.assertEqual(self.calls[-1], "held")
        self.assertEqual(self.s.status()["outbox"].get("waiting_context", 0), 0)

    async def test_shutdown_with_inflight_group_retains_budget_and_no_replay(self):
        self.now += 601
        self.enqueue("a")
        self.enqueue("b")
        self.now += 3
        self.result = RuntimeError("transport interrupted after write")
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            await self.drain()
        self.s.close()
        self.open()
        self.s.recover()
        await self.drain()
        self.assertEqual(self.calls, ["a\n\nb"])
        self.assertEqual(self.s.status()["outbox"], {"uncertain": 2})
        self.assertEqual(self.s.status()["push_used"], 1)

    async def test_last_slot_summary_keeps_distinct_sources_and_expired_notification(
        self,
    ):
        from wechat2dot.weixin import NotificationDispatch

        self.s.configure_notifications(enabled=True)
        self.out.push.budget = 1
        self.s.put("push_budget", 1)
        self.now += 601
        self.s.enqueue("long", 0, self.now, "text", "one")
        self.s.enqueue("long", 1, self.now, "text", "two")
        self.enqueue("short")
        await self.drain()
        self.assertEqual(self.calls, ["DOT 有 2 条新消息，回复任意内容即可收到。"])
        mid = self.s.queue_notification("expired", "expire", self.now + 10)[
            "notification_id"
        ]
        direct = NotificationDispatch(self.s, self)
        self.assertFalse(direct.tick())
        self.now += 12
        self.owner("renew")
        self.assertFalse(direct.tick())
        self.assertEqual(self.s.notification_status(mid)["status"], "expired")
        await self.drain()
        self.assertNotIn("expired", self.calls)
        self.assertCountEqual(self.calls[1:], ["one", "two", "short"])

    def setup_download(self, callback):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, Mock

        self.out.dot = SimpleNamespace(download_file=AsyncMock(side_effect=callback))
        self.out.b = SimpleNamespace(room_id="room", account_id="owner")
        self.out.client = Mock()
        self.out.client.send.return_value = {"message_id": "media-ok"}
        self.s.enqueue(
            "video", 0, self.now, "file", {"file_id": "f", "name": "clip.mp4"}
        )

    async def test_independent_notification_claim_takes_allowance_during_media_download(
        self,
    ):
        from wechat2dot.weixin import NotificationDispatch

        self.out.push.budget = 2
        self.s.put("push_budget", 2)
        self.s.configure_notifications(enabled=True)
        self.now += 601
        self.s.queue_notification("MCP", "race", self.now + 300)

        def download(*args):
            other = NativeStore(self.path, clock=lambda: self.now)
            self.addCleanup(other.close)
            self.assertTrue(NotificationDispatch(other, self).tick())
            return b"file", "clip.mp4", "video/mp4"

        self.setup_download(download)
        await self.drain()
        self.assertEqual(self.calls, ["MCP"])
        self.assertEqual(self.out.client.send.call_count, 1)
        self.assertIn("1 条新消息", self.out.client.send.call_args.args[1]["text"])
        self.assertEqual(self.s.status()["push_used"], 2)
        self.assertEqual(self.s.status()["outbox"].get("waiting_context"), 1)

    async def test_pause_during_download_blocks_network_write(self):
        def download(*args):
            self.s.put("paused", True)
            return b"file", "clip.mp4", "video/mp4"

        self.setup_download(download)
        self.assertFalse(await self.out.tick())
        self.assertEqual(self.s.status()["outbox"], {"queued": 1})
        self.out.client.send.assert_not_called()

    async def test_window_closing_during_download_blocks_network_write(self):
        def download(*args):
            self.now += 86401
            return b"file", "clip.mp4", "video/mp4"

        self.setup_download(download)
        self.assertFalse(await self.out.tick())
        self.assertEqual(self.s.status()["outbox"], {"waiting_context": 1})
        self.out.client.send.assert_not_called()

    async def test_stale_alert_and_pending_summary_expire_before_recovery_send(self):
        from wechat2dot.sync import alerts

        self.out.push.budget = 1
        self.s.put("push_budget", 1)
        self.now += 601
        alerts.update(self.s, "dot_login", True)
        self.assertTrue(await self.out.tick())
        self.assertEqual(self.s.status()["outbox"], {"queued": 1, "waiting_context": 1})
        self.now += 1
        alerts.update(self.s, "dot_login", False)
        self.assertTrue(await self.out.tick())
        self.assertEqual(self.calls, [])
        self.owner("return")
        self.s.notice("command:fresh", "status ok")
        await self.drain()
        self.assertNotIn("DOT 需要重新登录，请运行 wechat2dot login。", self.calls)
        self.assertIn("status ok", self.calls)

    async def test_cooldown_owner_change_and_binding_disable_during_download(self):
        cases = {
            "cooldown": lambda: self.s.put("wx_retry", self.now + 90),
            "new_route": lambda: self.owner("renew"),
            "disable": lambda: self.s.set_enabled(False),
        }
        for case, action in cases.items():
            with self.subTest(case=case):
                self.s.put("wx_retry", 0)
                self.s.set_enabled(True)

                def download(*args):
                    action()
                    return b"file", "clip.mp4", "video/mp4"

                self.setup_download(download)
                await self.out.tick()
                self.out.client.send.assert_not_called()
                self.assertEqual(self.s.status()["outbox"], {"queued": 1})
        self.assertEqual(self.s.status()["push_used"], 0)

    async def test_fresh_command_precedes_budget_held_messages(self):
        self.out.push.budget = 0
        self.s.put("push_budget", 0)
        self.now += 601
        self.enqueue("held")
        await self.drain()
        self.assertEqual(self.s.status()["outbox"], {"waiting_context": 1})
        self.now += 1
        self.owner("command")
        self.s.notice("command:latest", "current status")
        await self.drain()
        self.assertEqual(self.calls, ["current status", "held"])
