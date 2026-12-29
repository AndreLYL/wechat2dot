"""Native operator entry points, process exclusion, offline migration and queue-only MCP."""

import asyncio
from contextlib import closing, redirect_stdout
import io
import json
import os
from pathlib import Path
import plistlib
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

from wechat2dot.cli import main
from wechat2dot.config import Config, atomic_file
from wechat2dot.migrate import migrate, source_fingerprint
from wechat2dot.notification_mcp import Notifications
from wechat2dot.service import definition
from wechat2dot.sync.store import NativeStore
from wechat2dot.platform import private_directory
from wechat_dot_bridge import migrations
from wechat_dot_bridge.cli import acquire_lock
from wechat_dot_bridge.mcp import MCPServer
from wechat_dot_bridge.store import Store


class Operators(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.root = private_directory(self.base / "native")
        self.patch = patch.dict(os.environ, {"WECHAT2DOT_HOME": str(self.root)})
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def test_tunnel_guide_is_side_effect_free(self):
        for args in (["setup", "--mode", "official"], ["setup"]):
            with (
                patch("sys.stdin.isatty", return_value=True),
                patch("builtins.input", return_value="2"),
                patch("wechat2dot.setup_native.setup") as bind,
                redirect_stdout(io.StringIO()) as out,
            ):
                self.assertEqual(main(args), 0)
                bind.assert_not_called()
            self.assertIn("docs/DOCKER_OFFICIAL.md", out.getvalue())
            self.assertFalse(list(self.root.iterdir()))

    def test_existing_install_and_non_interactive_setup_do_not_prompt(self):
        for tty in (False, True):
            if tty:
                Config().save(self.root)
            with (
                patch("sys.stdin.isatty", return_value=tty),
                patch("builtins.input", side_effect=AssertionError),
                patch("wechat2dot.setup_native.setup", return_value=0) as bind,
            ):
                self.assertEqual(main(["setup", "--no-service"]), 0)
                bind.assert_awaited_once()

    def test_observation_recheck_requires_valid_clock(self):
        from wechat2dot.native import next_observation
        from wechat2dot.sync.latency import measured
        with closing(NativeStore(self.root / "state", clock=lambda: 100)) as store:
            store.db.execute("INSERT INTO native_seen VALUES ('s',141,'v',100,100,'observing')")
            self.assertAlmostEqual(next_observation(store, 2), 1.2)
            measured(store, "s", 141, 141.8, 100, False, 42)
            self.assertAlmostEqual(next_observation(store, 2), 0.35)
            measured(store, "s", 141, 156, 100, False, 42)
            self.assertAlmostEqual(next_observation(store, 2), 1.2)

    def test_config_paths_and_service_definitions(self):
        config = Config(bot_chat='本人 "机器人"', credentials="file")
        config.save(self.root)
        self.assertEqual(Config.load(self.root), config)
        agent = plistlib.loads(definition(self.root, "darwin")[1])
        self.assertTrue(agent["KeepAlive"])
        self.assertEqual(
            agent["ProgramArguments"][-3:], ["--home", str(self.root), "run"]
        )
        self.assertIn("Restart=always", definition(self.root, "linux")[1].decode())
        task = ET.fromstring(definition(self.root, "win32")[1])
        ns = {"s": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
        self.assertEqual(
            task.findtext(".//s:LogonType", namespaces=ns), "InteractiveToken"
        )
        self.assertIsNotNone(task.find(".//s:RestartOnFailure", ns))

    def test_backlog_policy_roundtrip_and_default_compatibility(self):
        Config().save(self.root)
        self.assertNotIn("backlog_policy", (self.root / "config.toml").read_text())
        self.assertEqual(Config.load(self.root).backlog_policy, "replay")
        Config(backlog_policy="archive").save(self.root)
        self.assertEqual(Config.load(self.root).backlog_policy, "archive")
        with self.assertRaises(ValueError):
            Config(backlog_policy="unknown").save(self.root)

    def test_offline_migration_keeps_ids_and_never_steals_worker_lock(self):
        source = private_directory(self.base / "old")
        state = private_directory(source / "state")
        locks = private_directory(source / "locks")
        atomic_file(
            source / "bridge.json",
            json.dumps({"state_dir": str(state), "lock_dir": str(locks)}),
        )
        with closing(Store(state)) as old:
            old.import_binding(
                {
                    "id": "wx",
                    "owner": "me",
                    "token": "fixture",
                    "base_url": "https://ilinkai.weixin.qq.com",
                }
            )
            old.set_enabled(True)
            old.configure_notifications(enabled=True)
            old.ingest(
                "wx",
                [
                    dict(
                        source_id="before",
                        peer="me",
                        text="old",
                        created_at=old.clock(),
                        context_token="a",
                    )
                ],
                "cursor",
            )
            note = old.queue_notification("test", "only", old.clock() + 400)
            old.claim_notification()
            old.finish_notification(note["notification_id"], "accepted")
        before = source_fingerprint(state)
        with acquire_lock(state / "worker.lock"), self.assertRaises(BlockingIOError):
            migrate(self.root, source)
        self.assertTrue(migrate(self.root, source)["migrated"])
        self.assertTrue(migrate(self.root, source)["reused"])
        self.assertEqual(source_fingerprint(state), before)
        with closing(NativeStore(self.root / "state")) as s:
            self.assertEqual(
                s.notification_status(note["notification_id"])["status"], "accepted"
            )
            self.assertEqual(s.accept_incoming(), 0)
        cfg = Config.load(self.root)
        self.assertEqual(cfg.legacy_state, str(state))
        self.assertEqual(cfg.old_locks, str(locks))
        with closing(Store(state)) as old:
            old.ingest("wx", [], "new-cursor")
        self.assertTrue(migrate(self.root, source)["migrated"])
        with closing(NativeStore(self.root / "state")) as current:
            self.assertEqual(current.get_binding()["cursor"], "new-cursor")
            current.put("identity", ["activated"])
        with closing(Store(state)) as old:
            old.ingest("wx", [], "later-cursor")
        with self.assertRaisesRegex(ValueError, "destination_already_has_state"):
            migrate(self.root, source)

    def test_offline_migration_accepts_legacy_state_without_notification_tables(self):
        source = private_directory(self.base / "old")
        state = private_directory(source / "state")
        locks = private_directory(source / "locks")
        atomic_file(
            source / "bridge.json",
            json.dumps({"state_dir": str(state), "lock_dir": str(locks)}),
        )
        database = state / "bridge.sqlite3"
        atomic_file(database, "")
        # v0.2.0-alpha.2 shipped schema 8, before notifications were added.
        with (
            closing(sqlite3.connect(database, isolation_level=None)) as db,
            patch.object(migrations, "MIGRATIONS", migrations.MIGRATIONS[:8]),
            patch.object(migrations, "SCHEMA_VERSION", 8),
        ):
            migrations.migrate(db)
            db.execute(
                "INSERT INTO binding(id,owner,token,base_url,cursor) VALUES(?,?,?,?,?)",
                ("wx", "me", "fixture", "https://ilinkai.weixin.qq.com", "old-cursor"),
            )
            db.execute(
                "INSERT INTO messages(id,account,peer,source_id,text,created_at) "
                "VALUES(?,?,?,?,?,?)",
                ("old-message", "wx", "me", "before", "old", 100),
            )
            self.assertEqual(
                db.execute(
                    "SELECT name FROM sqlite_master WHERE name IN "
                    "('notifications','notification_policy')"
                ).fetchall(),
                [],
            )
        original = database.read_bytes()

        self.assertTrue(migrate(self.root, source)["source_preserved"])
        self.assertTrue(migrate(self.root, source)["reused"])
        self.assertEqual(database.read_bytes(), original)
        with closing(NativeStore(self.root / "state")) as current:
            self.assertEqual(current.get_binding()["cursor"], "old-cursor")
            self.assertEqual(
                current.db.execute("SELECT id FROM messages").fetchone()[0],
                "old-message",
            )
            self.assertEqual(current.accept_incoming(), 0)

        with closing(sqlite3.connect(database, isolation_level=None)) as db:
            db.execute("UPDATE binding SET cursor=?", ("new-cursor",))
        self.assertTrue(migrate(self.root, source)["source_preserved"])
        with closing(NativeStore(self.root / "state")) as current:
            self.assertEqual(current.get_binding()["cursor"], "new-cursor")
            self.assertEqual(current.accept_incoming(), 0)

    def test_renew_weixin_preserves_owner_cursor_and_queue(self):
        from wechat2dot.setup_native import renew_weixin

        cfg = Config(credentials="file")
        binding = dict(
            id="account",
            owner="owner",
            token="old",
            base_url="https://ilinkai.weixin.qq.com",
        )
        with closing(NativeStore(self.root / "state")) as target:
            target.import_binding(dict(binding, cursor="last"))
            target.set_enabled(True)
            target.pause_session()
            target.resume_session()
            self.assertFalse(target.get_binding()["enabled"])

            def scan(folder, no_browser):
                with closing(Store(folder)) as fresh:
                    fresh.import_binding(dict(binding, token="new", owner="someone"))

            with (
                patch("wechat2dot.setup_native.bind_weixin", scan),
                self.assertRaisesRegex(ValueError, "binding_changed"),
            ):
                renew_weixin(target, cfg)
            self.assertEqual(target.get_binding()["token"], "old")

            def rescan(folder, no_browser):
                with closing(Store(folder)) as fresh:
                    fresh.import_binding(dict(binding, token="new"))

            with patch("wechat2dot.setup_native.bind_weixin", rescan):
                renew_weixin(target, cfg)
            self.assertEqual(target.get_binding()["token"], "new")
            self.assertEqual(target.get_binding()["cursor"], "last")
            self.assertTrue(target.get_binding()["enabled"])

    def test_upgrade_checks_install_owner_before_stopping_service(self):
        from wechat2dot.admin import execute

        with (
            patch("wechat2dot.admin.shutil.which", return_value="/fixture/uv"),
            patch(
                "wechat2dot.admin.subprocess.check_output", return_value=str(self.base)
            ),
            patch("wechat2dot.service.manage") as service,
        ):
            with self.assertRaisesRegex(ValueError, "does_not_own"):
                execute("upgrade", [])
            service.assert_not_called()

    def test_native_status_without_setup_has_no_database_side_effect(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(["status", "--json"]), 2)
        self.assertEqual(json.loads(out.getvalue())["issues"], ["setup_required"])
        self.assertFalse((self.root / "state/bridge.sqlite3").exists())

    def test_status_uses_current_health_not_previous_failures(self):
        with closing(NativeStore(self.root / "state")) as s:
            s.import_binding(
                {
                    "id": "wx",
                    "owner": "me",
                    "token": "fixture",
                    "base_url": "https://ilinkai.weixin.qq.com",
                }
            )
            s.set_enabled(True)
            s.ingest(
                "wx",
                [
                    dict(
                        source_id="x",
                        peer="me",
                        text="/ping",
                        created_at=s.clock(),
                        context_token="context",
                    )
                ],
                "c",
            )
            for key in ("wx_ok", "dot_ok", "heartbeat"):
                s.put(key, s.clock())
            s.event("old_test_failure")
            self.assertTrue(s.status()["healthy"])
            self.assertIn("old_test_failure", s.status()["history_24h"])

    def test_queue_only_mcp_contract(self):
        with closing(NativeStore(self.root / "state")) as s:
            s.import_binding(
                {
                    "id": "wx",
                    "owner": "me",
                    "token": "fixture",
                    "base_url": "https://ilinkai.weixin.qq.com",
                }
            )
            s.set_enabled(True)
            s.configure_notifications(enabled=True)
            api = Notifications(MCPServer(s, None))

            def request(method, params):
                return api.handle(
                    dict(jsonrpc="2.0", id=1, method=method, params=params)
                )

            tools = request("tools/list", {})["result"]["tools"]
            self.assertEqual(
                {t["name"] for t in tools},
                {
                    "send_weixin_notification",
                    "get_weixin_notification_status",
                    "set_weixin_notifications_paused",
                },
            )
            payload = dict(
                name="send_weixin_notification",
                arguments=dict(
                    notification_key="one", text="new", expires_at=s.clock() + 60
                ),
            )
            result = request("tools/call", payload)["result"]["structuredContent"]
            self.assertEqual(result["status"], "queued")
            self.assertEqual(
                request("tools/call", payload)["result"]["structuredContent"][
                    "notification_id"
                ],
                result["notification_id"],
            )
            self.assertIn(
                "error",
                request("tools/call", dict(name="read_weixin_message", arguments={})),
            )


class NativeDaemon(unittest.IsolatedAsyncioTestCase):
    async def test_owner_poll_to_room_and_back_with_persistent_cursors(self):
        await self._round_trip(push_event=True)

    async def test_connected_room_rechecks_and_forwards_when_push_event_is_missing(self):
        await self._round_trip(push_event=False, idle=True)

    async def test_active_room_rechecks_quickly_without_a_push_event(self):
        await self._round_trip(push_event=False)

    async def test_room_rechecks_after_an_event_precedes_message_visibility(self):
        await self._round_trip(push_event=False, early_event=True)

    async def test_outbound_delivery_continues_during_slow_inbound_work(self):
        for stage in ("download", "upload"):
            with self.subTest(stage=stage):
                await self._round_trip(push_event=True, blocked_stage=stage)

    async def test_slow_typing_ticket_does_not_delay_room_post_or_send(self):
        await self._round_trip(push_event=True, blocked_stage="typing")

    async def _round_trip(self, *, push_event, blocked_stage=None, early_event=False, idle=False):
        from contextlib import ExitStack
        from threading import Event
        import time
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from wechat2dot.native import service_loop
        from wechat2dot.dot.client import Binding
        from wechat2dot.dot.http import Response
        from wechat2dot.sync.incoming import Incoming
        from wechat2dot.sync.room import RoomReader

        binding = Binding("account", "dot", "room", ("agent",), ("owner",), "DOT")

        reply_added = asyncio.Event()
        read_before_reply = asyncio.Event()
        event_sent = asyncio.Event()
        read_after_event = asyncio.Event()
        read_after_delivery = asyncio.Event()
        recheck_delays = []
        received = []
        slow_started = Event()
        release_download = Event()
        inbox_tick = Incoming.tick

        def slow_download():
            slow_started.set()
            release_download.wait()

        async def slow_receive(inbox, read_room):
            if reply_added.is_set():
                slow_started.set()
                await asyncio.Event().wait()
            return await inbox_tick(inbox, read_room)

        class Room:
            def __init__(self):
                self.messages_by_id = []
                self.posts = []

            async def messages(self, *args, **kwargs):
                page = list(self.messages_by_id)
                if self.posts and not reply_added.is_set():
                    read_before_reply.set()
                    if event_sent.is_set():
                        read_after_event.set()
                if received:
                    read_after_delivery.set()
                return page

            async def send(self, rid, text, request, account, files):
                self.posts.append(text)
                self.messages_by_id.append(
                    dict(
                        id="human",
                        account_user_id="owner",
                        created_at=time.time(),
                        content={"text": text},
                        request_id=request,
                    )
                )
                if not push_event:
                    await read_before_reply.wait()
                if early_event:
                    await read_after_event.wait()
                self.messages_by_id.append(
                    dict(
                        id="answered",
                        account_user_id="agent",
                        created_at=time.time(),
                        content={"text": "outbound fixture"},
                    )
                )
                reply_added.set()
                return Response(201, {"request_id": request}, {})

        class Socket:
            connected = True

            def __init__(self, dot, event, resync):
                self.event = event

            async def run(self):
                if push_event:
                    await reply_added.wait()
                    self.event("room", "message")
                elif early_event:
                    await read_before_reply.wait()
                    event_sent.set()
                    self.event("room", "message")
                await asyncio.Event().wait()

        async def room_wait_for(awaitable, timeout):
            if read_before_reply.is_set() and not reply_added.is_set():
                recheck_delays.append(timeout)
            # Speed up idle checks without replacing the scheduled interval being tested.
            return await asyncio.wait_for(awaitable, 0.05 if timeout >= 15 else timeout)

        def poll(binding_row):
            msgs = (
                []
                if binding_row["cursor"] == "seen"
                else [
                    dict(
                        from_user_id="owner",
                        to_user_id="wx",
                        message_id=123,
                        context_token="fixture-context",
                        message_type=1,
                        message_state=2,
                        item_list=[
                            {"type": 1, "text_item": {"text": "inbound fixture"}}
                        ],
                    )
                ]
            )
            return {"msgs": msgs, "get_updates_buf": "seen"}

        def send(binding_row, payload):
            received.append(payload["text"])
            return {"ret": 0, "message_id": "weixin-receipt"}

        room = Room()
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            root = private_directory(Path(tmp).resolve() / "root")
            s = stack.enter_context(closing(NativeStore(root / "state")))
            s.import_binding(
                dict(
                    id="wx",
                    owner="owner",
                    token="fixture",
                    base_url="https://ilinkai.weixin.qq.com",
                )
            )
            s.set_enabled(True)
            s.pin(binding)
            s.put("members", [binding.dot_members, binding.human_members])
            cfg = Config(
                credentials="file",
                account_id="account",
                room_id="room",
                dot_id="dot",
                auto_ping=False,
            )
            await RoomReader(s, room, binding).read()
            stack.enter_context(patch.dict(os.environ, {"WECHAT2DOT_HOME": str(root)}))
            stack.enter_context(
                patch("wechat2dot.native.discover", AsyncMock(return_value=binding))
            )
            stack.enter_context(patch("wechat2dot.native.DotClient", return_value=room))
            stack.enter_context(patch("wechat2dot.native.DotLive", Socket))
            if idle:
                stack.enter_context(patch("wechat2dot.native.ROOM_ACTIVE_WINDOW", 0))
            if blocked_stage == "download":
                stack.enter_context(
                    patch("wechat2dot.native.MediaWorker.tick", side_effect=slow_download)
                )
            elif blocked_stage == "upload":
                stack.enter_context(patch.object(Incoming, "tick", slow_receive))
            if not push_event:
                native_asyncio = SimpleNamespace(**dict(vars(asyncio), wait_for=room_wait_for))
                stack.enter_context(patch("wechat2dot.native.asyncio", native_asyncio))
            stack.enter_context(
                patch("wechat_dot_bridge.transport.IlinkClient.poll", side_effect=poll)
            )
            stack.enter_context(
                patch("wechat_dot_bridge.transport.IlinkClient.send", side_effect=send)
            )
            lifecycle = stack.enter_context(patch("wechat_dot_bridge.transport.IlinkClient.notify_lifecycle"))
            ticket = stack.enter_context(patch("wechat_dot_bridge.transport.IlinkClient.typing_ticket", return_value="ticket"))
            if blocked_stage == "typing":
                def slow_ticket(*_):
                    slow_download()
                    return "ticket"
                ticket.side_effect = slow_ticket
            stack.enter_context(patch("wechat_dot_bridge.transport.IlinkClient.send_typing"))
            stack.enter_context(patch("wechat_dot_bridge.transport.IlinkClient.stop_typing"))
            worker = asyncio.create_task(service_loop(root, cfg, s, stack))
            try:
                async with asyncio.timeout(15):
                    while (
                        not received
                        or s.status()["outbox"].get("accepted") != 1
                        or (not push_event and not read_after_delivery.is_set())
                    ):
                        if worker.done():
                            worker.result()
                        await asyncio.sleep(0.1)
                self.assertEqual(room.posts, ["inbound fixture"])
                self.assertEqual(received, ["outbound fixture"])
                if blocked_stage:
                    self.assertTrue(slow_started.is_set())
                if not push_event:
                    expected_delays = [15] if idle else [2]
                    if early_event:
                        expected_delays.append(1)
                    self.assertEqual(recheck_delays, expected_delays)
                self.assertEqual(s.status()["outbox"], {"accepted": 1})
                self.assertEqual(s.status()["inbox"], {"accepted": 1})
            except TimeoutError:
                self.fail(
                    f"daemon did not complete round trip: {s.status()}, room posts {room.posts!r}, seen {list(map(tuple, s.db.execute('select id,state from native_seen')))}"
                )
            finally:
                release_download.set()
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
            self.assertEqual([call.kwargs["started"] for call in lifecycle.call_args_list], [True, False])
