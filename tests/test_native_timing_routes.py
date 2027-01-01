"""Native timing and routing tests. Both network endpoints and the wall clock are fixtures."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from wechat2dot.config import Config
from wechat2dot.dot.client import Binding
from wechat2dot.dot.http import Response
from wechat2dot.native import next_observation
from wechat2dot.platform import private_directory
from wechat2dot.sync import latency
from wechat2dot.sync.incoming import Incoming
from wechat2dot.sync.room import RoomReader
from wechat2dot.sync.route_clock import receipt
from wechat2dot.sync.store import NativeStore
from wechat2dot.weixin import NotificationDispatch, Outgoing

B = Binding("account", "dot", "room", ("agent",), ("owner",), "DOT")
BASE = 1800000000


class NativeTimingRoutes(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        # Windows temporary directories inherit ACLs. Create the application
        # home with the same owner-only permissions as a real installation.
        self.root = private_directory(Path(tmp.name).resolve() / "native")
        self.now = BASE
        self.s = NativeStore(self.root / "state", clock=lambda: self.now)
        self.addCleanup(self.s.close)
        self.s.import_binding(
            dict(
                id="wx",
                owner="private-owner",
                token="fixture",
                base_url="https://ilinkai.weixin.qq.com",
            )
        )
        self.s.set_enabled(True)
        self.s.pin(B)
        self.s.put("dot_clock_offset", 42)
        self.dot = SimpleNamespace(clock_offset=42, send=AsyncMock(side_effect=self.post))
        self.reader = RoomReader(self.s, self.dot, B)
        self.inbox = Incoming(self.s, self.dot, B, 86400)
        self.out = Outgoing(self.s, self.dot, B, client=self)
        self.calls = []
        self.result = {"message_id": "private-receipt"}

    async def post(self, room, text, request_id, account, files):
        self.now += 0.25
        return Response(201, {"request_id": request_id, "id": "private-dot-input"}, {})

    def send(self, binding, reply):
        self.calls.append(reply["text"])
        return self.result

    def owner(self, key="first", text="private-question", *, created=None, received=None):
        self.s.ingest(
            "wx",
            [
                dict(
                    peer="private-owner",
                    source_id="private-" + key,
                    text=text,
                    created_at=self.now + 42 if created is None else created,
                    received_at=self.now if received is None else received,
                    context_token="private-context-" + key,
                )
            ],
            key,
        )

    def observe(self, key, *, target=None, age=0.75, streaming=False):
        stamp = self.now + self.dot.clock_offset - age
        item = dict(
            id=key,
            account_user_id="agent",
            created_at=stamp,
            updated_at=stamp,
            status="streaming" if streaming else "done",
            content={"text": key},
        )
        if target:
            item["reply_to"] = {"message_id": target}
        with self.s._transaction():
            self.reader.observe(item, stamp, self.now)

    async def drain(self):
        for _ in range(10):
            if not await self.out.tick():
                return
        self.fail("outbox did not become idle")

    def test_instant_first_is_explicit_boolean_and_default_config_is_compatible(self):
        Config().save(self.root)
        self.assertNotIn("instant_first_push", (self.root / "config.toml").read_text())
        self.assertFalse(Config.load(self.root).instant_first_push)
        Config(instant_first_push=True).save(self.root)
        self.assertTrue(Config.load(self.root).instant_first_push)
        for value in (1, "true", None):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "invalid_config"):
                Config(instant_first_push=value).validate()

    async def test_skewed_fresh_route_allows_text_command_and_notification_with_zero_budget(self):
        self.out.push.budget = 0
        self.s.put("push_budget", 0)
        self.owner(text="/w2d-speed")
        self.now += 0.125
        await self.inbox.tick(self.reader.read)
        self.dot.send.assert_not_awaited()
        await self.drain()
        command = latency.recent(self.s.db)["inbound"][0]
        self.assertEqual(command["path"], "command")
        self.assertEqual(command["command_received_to_http"], 0.125)
        self.assertIsNone(command["post_elapsed"])
        self.s.configure_notifications(enabled=True)
        self.s.queue_notification("notice", "notice-key", self.now + 60)
        self.assertTrue(NotificationDispatch(self.s, self).tick())
        self.now += 1
        self.observe("answer")
        await self.drain()
        self.assertEqual(self.calls[1:], ["notice", "answer"])
        self.assertEqual(self.s.status()["push_used"], 0)
        self.assertEqual(latency.recent(self.s.db)["outbound"][0]["path"], "reply_window")

    def test_streaming_alone_preserves_poll_frequency(self):
        self.observe("stream", age=0.25, streaming=True)
        self.assertEqual(next_observation(self.s, 2), 2)
        self.now += 10
        self.assertEqual(next_observation(self.s, 2), 2)

    def test_old_observing_message_does_not_mask_newer_reply(self):
        self.observe("old", age=0.125)
        self.now += 10
        self.assertAlmostEqual(next_observation(self.s, 2), 1.2, places=5)
        self.observe("fresh", age=0.125)
        self.assertAlmostEqual(next_observation(self.s, 2), 0.425, places=5)
        self.assertEqual(next_observation(self.s, 0.2), 0.2)

    def test_reply_window_uses_both_clocks_and_never_rejuvenates_replays(self):
        self.owner()
        ctx = self.out.route()
        self.assertEqual(receipt(self.s, ctx, BASE + 600, 600), BASE)
        self.assertIsNone(receipt(self.s, ctx, BASE + 600.01, 600))
        self.assertIsNone(receipt(self.s, ctx, BASE - 1, 600))
        for delta in (-601, 6):
            with self.subTest(delta=delta):
                modified = dict(ctx, created_at=BASE + 42 + delta)
                self.assertIsNone(receipt(self.s, modified, BASE, 600))
        self.assertIsNone(receipt(self.s, ctx, BASE, 600, offset=float("nan")))
        # A locally assigned timestamp has no remote offset to apply.
        local = dict(ctx, created_at=BASE)
        self.assertEqual(receipt(self.s, local, BASE + 590, 600), BASE)
        self.assertIsNone(receipt(self.s, local, BASE + 601, 600))

    async def test_negative_offset_and_older_dot_message_do_not_open_wrong_window(self):
        self.dot.clock_offset = -42
        self.s.put("dot_clock_offset", -42)
        self.owner(created=BASE - 42)
        self.now += 1
        self.observe("old", age=2)
        self.observe("new")
        self.out.push.budget = 0
        await self.drain()
        self.assertEqual(self.calls, ["new"])
        self.assertEqual(self.s.status()["outbox"], {"waiting_context": 1, "accepted": 1})
        self.assertEqual(self.s.status()["push_used"], 0)

    async def test_stale_download_and_expired_credential_do_not_bypass_limits(self):
        self.owner(created=BASE + 42 - 601)
        self.s.put("push_budget", 0)
        self.out.push.budget = 0
        self.out.push.instant_first = True
        self.s.configure_notifications(enabled=True)
        self.s.queue_notification("late", "late-key", self.now + 60)
        self.assertFalse(NotificationDispatch(self.s, self).tick())
        self.observe("late-answer")
        await self.drain()
        self.assertEqual(self.s.status()["outbox"], {"waiting_context": 1})
        self.now += 86400
        self.out.push.budget = None
        self.observe("expired")
        await self.drain()
        self.assertFalse(self.calls)
        self.assertEqual(self.s.get("outbox_block")["reason"], "context")

    async def test_instant_first_only_skips_isolated_unlimited_push_then_merges_burst(self):
        self.owner()
        self.now += 601
        self.out.push.instant_first = True
        self.observe("first")
        await self.drain()
        self.assertEqual(self.calls, ["first"])
        self.now += 1
        self.observe("second")
        await self.drain()
        self.now += 2
        self.observe("third")
        await self.drain()
        self.assertEqual(self.calls, ["first"])
        self.now += 1
        await self.drain()
        self.assertEqual(self.calls, ["first", "second\n\nthird"])
        self.assertEqual(self.s.status()["push_used"], 2)
        report = latency.recent(self.s.db)
        self.assertEqual(report["groups"]["push"]["n"], 3)
        self.assertEqual(report["groups"]["push"]["missing_accept"], 0)
        member, leader, isolated = report["outbound"]
        self.assertEqual([r["ready_to_send"] for r in (member, leader, isolated)], [1, 3, 0])
        self.assertTrue(member["merged"])
        self.assertFalse(leader["merged"])
        self.assertEqual(member["send_rtt"], leader["send_rtt"])
        self.assertIsNotNone(member["send_rtt"])

    async def test_instant_first_requires_fresh_dot_time_even_for_newly_queued_backfill(self):
        self.owner()
        self.now += 601
        self.out.push.instant_first = True
        for key, created_age, updated_age, offset, instant in (
            ("old", 30, 15.01, 42, False),
            ("future", 1, -1.01, 42, False),
            ("no-offset", 2, 1, None, False),
            ("no-timing", None, None, None, False),
            ("recent-update", 100, 15, 42, True),
            ("fallback-created", 15, None, 42, True),
            ("tolerated-skew", 2, -1, 42, True),
        ):
            with self.subTest(key=key):
                self.now += 10  # Ensure the previous burst has ended.
                remote = self.now + 42
                stamp = remote - (created_age or 0)
                if created_age is not None:
                    updated = None if updated_age is None else remote - updated_age
                    latency.measured(self.s, key, stamp, updated, self.now, False, offset)
                self.s.enqueue(key, 0, stamp, "text", key)
                await self.drain()
                self.assertEqual(key in self.calls, instant)
                self.now += 3
                await self.drain()
                self.assertEqual(self.calls.count(key), 1)

    async def test_unknown_instant_push_does_not_replay_or_synthesize_acceptance(self):
        self.owner()
        self.now += 601
        self.out.push.instant_first = True
        self.result = {}
        self.observe("unconfirmed")
        await self.drain()
        self.now += 120
        self.s.recover()
        await self.drain()
        self.assertEqual(self.calls, ["unconfirmed"])
        self.assertEqual(self.s.status()["push_used"], 1)
        data = latency.recent(self.s.db)
        self.assertEqual(data["outbound"][0]["state"], "uncertain")
        self.assertEqual(data["groups"]["push"]["missing_accept"], 1)
        self.assertEqual(data["groups"]["push"]["done_to_first_accept"]["n"], 0)

    async def test_finite_budget_preserves_merge_then_reserves_last_reminder(self):
        self.owner()
        self.now += 601
        self.out.push.instant_first = True
        self.out.push.budget = 2
        self.observe("one")
        await self.drain()
        self.assertFalse(self.calls)
        self.now += 1
        self.observe("two")
        self.now += 2
        await self.drain()
        self.assertEqual(self.calls, ["one\n\ntwo"])
        self.observe("held")
        await self.drain()
        self.assertIn("1 条新消息", self.calls[-1])
        self.assertEqual(self.s.status()["push_used"], 2)
        self.assertTrue(latency.recent(self.s.db, 1)["outbound"][0]["held"])
        self.now += 1
        self.owner("renew")
        await self.drain()
        self.assertEqual(self.calls[-1], "held")
        self.assertEqual(self.s.status()["push_used"], 2)

    async def test_ret_minus_two_holds_even_opted_in_until_new_owner_message(self):
        self.owner()
        self.now += 601
        self.out.push.instant_first = True
        self.result = {"ret": -2}
        self.observe("blocked")
        await self.drain()
        self.now += 120
        await self.drain()
        self.assertEqual(self.calls, ["blocked"])
        self.assertEqual(self.s.status()["push_used"], 0)
        self.assertEqual(self.s.status()["outbox"], {"waiting_context": 1})
        self.owner("recover")
        self.result = {"message_id": "private-ok"}
        await self.drain()
        self.assertEqual(self.calls.count("blocked"), 2)  # A catch-up summary may precede replay.
        row = latency.recent(self.s.db)["groups"]["reply_window"]
        self.assertEqual(row["retried"], 1)

    async def test_recent_links_only_explicit_accepted_post_and_preserves_stream_signal(self):
        self.owner()
        self.now += 0.125
        await self.inbox.tick(self.reader.read)
        self.s.room_signals["private-reply"] = self.now
        self.now += 0.625
        self.observe("private-reply", target="private-dot-input", streaming=True)
        self.assertNotIn("private-reply", self.s.room_signals)
        self.now += 0.5
        self.observe("private-reply", age=1.25)
        await self.drain()
        self.now += 1
        self.observe("private-unrelated")
        await self.drain()
        data = latency.recent(self.s.db)
        received = data["inbound"][0]
        self.assertEqual(received["received_to_last_post"], 0.125)
        self.assertEqual(received["received_to_last_post_result"], 0.375)
        self.assertEqual(received["post_result"], "201")
        self.assertIsNotNone(received["post_elapsed"])
        other, linked = data["outbound"]
        self.assertIsNone(other["linked_received_to_first_accept"])
        self.assertEqual(linked["linked_received_to_first_accept"], 1.5)
        self.assertEqual(linked["signal_to_seen"], 0.625)
        self.assertEqual(linked["seen_to_done"], 0.5)
        group = data["groups"]["reply_window"]
        self.assertEqual(group["linked_received_to_first_accept"]["n"], 1)
        self.assertEqual(group["done_to_first_accept"]["n"], 2)
        self.assertEqual(latency.recent(self.s.db, 1)["outbound"], [other])
        encoded = json.dumps(data, allow_nan=False)
        for value in ("private-", "https://", str(BASE), self.out.route()["context_id"]):
            self.assertNotIn(value, encoded)
        for table, field in (("native_out", "id"), ("native_in", "request_id")):
            for (value,) in self.s.db.execute(f"SELECT {field} FROM {table}"):
                self.assertNotIn(value, encoded)

    async def test_ambiguous_links_and_clock_reversal_are_not_samples(self):
        self.owner()
        await self.inbox.tick(self.reader.read)
        self.now += 1
        self.owner("another")
        await self.inbox.tick(self.reader.read)
        self.now += 2
        self.s.room_signals["reply"] = self.now + 1
        self.observe("reply", target="private-dot-input")
        await self.drain()
        row = latency.recent(self.s.db)["outbound"][0]
        self.assertIsNone(row["signal_to_seen"])
        self.assertIsNone(row["linked_received_to_first_accept"])
        for limit in (0, -1, 201, None, True, 1.0, "3"):
            with self.subTest(limit=limit), self.assertRaisesRegex(ValueError, "invalid_limit"):
                latency.recent(self.s.db, limit)
