"""Offline timing and protocol fixtures; no credentials or live sends."""
import asyncio
import threading
import unittest
from email.utils import formatdate
from unittest.mock import Mock, patch

from wechat2dot import DEFAULT_CHANNEL_VERSION, __version__
from wechat2dot.dot.client import DotClient
from wechat2dot.dot.http import Response
from wechat2dot.weixin import Presence
from wechat_dot_bridge.errors import BridgeError
from wechat_dot_bridge.transport import IlinkClient


class PresenceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 10
        self.ctx = "one"
        self.client = Mock()
        self.client.typing_ticket.side_effect = lambda _, ctx: f"ticket-{ctx}"
        self.p = Presence(self.client, lambda: ("owner", self.ctx) if self.ctx else None,
                          clock=lambda: self.now)

    async def test_start_refresh_cancel_and_reuse_only_same_context(self):
        p, c = self.p, self.client
        p.activity(owner=True)
        self.assertEqual(await p.update(), 5)
        self.assertEqual(c.typing_ticket.call_count, 1)
        self.now += 5
        self.assertEqual(await p.update(), 5)
        self.assertEqual(c.typing_ticket.call_count, 1)
        p.stop()
        await p.update()
        c.send_typing.assert_called_with("owner", "ticket-one", 2)
        p.activity(source="first")
        await p.update()
        self.assertEqual(c.typing_ticket.call_count, 1)
        self.ctx = "two"
        p.activity(owner=True)
        await p.update()
        self.assertEqual(c.typing_ticket.call_count, 2)
        self.assertEqual(c.send_typing.call_args_list[-2].args, ("owner", "ticket-one", 2))
        self.assertEqual(c.send_typing.call_args.args, ("owner", "ticket-two", 1))
        self.ctx = None
        await p.update()
        self.assertIsNone(p.started)
        c.send_typing.assert_called_with("owner", "ticket-two", 2)

    async def test_ticket_expiry_idle_and_shutdown(self):
        p, c = self.p, self.client
        p.activity()
        await p.update()
        self.now += 30
        await p.update()
        self.assertIsNone(p.started)
        self.now += 510
        p.activity()
        await p.update()
        self.assertEqual(c.typing_ticket.call_count, 2)
        await p.close()
        c.stop_typing.assert_called_once_with("owner", "ticket-one")
        self.assertFalse(p.cache)

    async def test_hard_cap_despite_continued_room_and_heartbeat_activity(self):
        p = self.p
        p.activity()
        await p.update()
        for _ in range(61):
            self.now += 5
            p.activity(ttl=10)
            await p.update()
        self.assertIsNone(p.started)
        self.assertTrue(p.hard_stopped)
        self.now += 11
        p.activity(ttl=10)
        await p.update()
        self.assertIsNotNone(p.started)

    async def test_idle_presence_loop_exits_on_close_even_without_task_cancel(self):
        task = asyncio.create_task(self.p.run())
        await asyncio.sleep(0)
        await self.p.close()
        async with asyncio.timeout(1):
            await task
        self.p.activity(owner=True)
        self.assertIsNone(self.p.started)

    async def test_three_failures_open_breaker_without_retrying(self):
        self.client.typing_ticket.side_effect = BridgeError("typing_unavailable")
        p = self.p
        for _ in range(5):
            p.activity(owner=True)
            await p.update()
            await p.update()
        self.assertEqual(self.client.typing_ticket.call_count, 3)
        self.now += 600
        p.activity(owner=True)
        await p.update()
        self.assertEqual(self.client.typing_ticket.call_count, 4)

    async def test_cancel_while_getconfig_is_blocked_never_lights(self):
        entered, release = threading.Event(), threading.Event()

        def ticket(*args):
            entered.set()
            release.wait(2)
            return "ticket"

        self.client.typing_ticket.side_effect = ticket
        self.p.activity(owner=True)
        task = asyncio.create_task(self.p.update())
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 1))
            self.p.stop()
        finally:
            release.set()
        await task
        self.client.send_typing.assert_not_called()


class ProtocolTests(unittest.TestCase):
    def test_dates_use_ten_most_recent_valid_samples(self):
        client = DotClient(None, None)
        self.assertIsNone(client.clock_offset)
        for offset in [200] * 10 + list(range(10)):
            client._sample_clock(Response(200, {}, {"date": formatdate(2000 + offset, usegmt=True)}), 2000)
        for value in ("invalid", None):
            client._sample_clock(Response(200, {}, {"Date": value}), 2000)
        self.assertEqual(client.clock_offset, 4.5)
        self.assertEqual(len(client.clock_samples), 10)

    def test_lifecycle_identity_and_override(self):
        binding = {"id": "wx", "token": "fixture", "owner": "owner"}
        for version in (DEFAULT_CHANNEL_VERSION, "0.1.0"):
            client = IlinkClient(channel_version=version)
            expected = {"channel_version": version, "bot_agent": f"wechat2dot/{__version__}"}
            with patch.object(client, "_post", return_value={"ret": 0}) as post:
                client.notify_lifecycle(binding, started=True)
            self.assertEqual(post.call_args.args[1:], ("/ilink/bot/msg/notifystart", {"base_info": expected}, 3))
            with patch("wechat_dot_bridge.transport.lifecycle_stop",
                       return_value=Mock(status=200, body=b'{"ret":0}')) as stop:
                client.notify_lifecycle(binding, started=False)
            import json
            self.assertEqual(json.loads(stop.call_args.args[1]), {"base_info": expected})
