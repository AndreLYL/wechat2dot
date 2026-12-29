"""The single native worker. Socket triggers REST reconciliation, transport loops run independently."""

import asyncio
from contextlib import ExitStack, closing
import hashlib
import json
import os
import signal
import sys
import time

from wechat_dot_bridge.cli import acquire_lock
from wechat_dot_bridge.media import MediaWorker, configure_network as media_network
from wechat_dot_bridge.net_transport import cancel_all, reset_cancellation
from wechat_dot_bridge.transport import IlinkClient, WeixinWorker, configure_network
from .config import Config, atomic_file
from . import DEFAULT_CHANNEL_VERSION
from .dot.auth import Auth, AuthRequired, AuthUnavailable
from .dot.client import (
    AccountChanged,
    DotClient,
    DotError,
    DotProtocolError,
    binding_for,
    timestamp_of,
)
from .dot.http import Http, NetworkError
from .dot.live import DotLive
from .keepalive import Keepalive
from .platform import private_directory
from .sync.incoming import Incoming
from .sync import alerts
from .sync.cards import update_cards
from .sync.room import RoomReader
from .sync.store import NativeStore, digest
from .vault import token_store
from .weixin import NotificationDispatch, Outgoing, Presence


ROOM_IDLE_RECHECK = 15
ROOM_ACTIVE_WINDOW = 120


def next_observation(store, default):
    """One early recheck only when the same server-age gate is about to open."""
    now = store.clock()
    row = store.db.execute(
        """SELECT count(*), min(CASE WHEN n.observed+1.2<=? THEN NULL
                      WHEN l.updated>=l.created AND
                           l.updated-l.clock_offset BETWEEN ? AND ?
                      THEN min(n.observed+1.2, l.updated-l.clock_offset+0.55)
                      ELSE n.observed+1.2 END)
           FROM native_seen n LEFT JOIN native_latency l ON l.source=n.id
           WHERE n.state='observing'""",
        (now, now - 0.5, now + 0.5),
    ).fetchone()
    if not row[0]:
        return default
    # Keep the previous bounded cadence for old unsupported messages.
    return min(default, max(0.15, row[1] - now)) if row[1] is not None else min(default, 1.2)


async def discover(client, auth, config, choose=None):
    _, account = await auth.access()
    if config.account_id and config.account_id != account:
        raise AccountChanged("account_changed")
    dots = await client.list_dots(account_id=account)
    if config.dot_id:
        dots = [d for d in dots if d["id"] == config.dot_id]
    if not dots:
        raise DotError("主 Dot 不可用", code="no_dot")
    if len(dots) > 1:
        if choose is None:
            raise DotError("select_dot", code="select_dot")
        dots = [choose(dots)]
    b = binding_for(dots[0], account)
    if config.room_id and b.room_id != config.room_id:
        raise AccountChanged("room_changed")
    return b


async def service_loop(root, config, s, stack):
    state = s.directory
    configure_network(config.dns)
    media_network(None, config.dns)
    http = Http(dns=config.dns)
    auth = Auth(token_store(config), http)
    dot = DotClient(http, auth, max_upload_bytes=config.inbound_file_bytes)
    if not (
        config.account_id and config.dot_id and config.room_id and s.get("members")
    ):
        raise ValueError("setup_required")
    from .dot.client import Binding

    reset_cancellation()
    members = s.get("members")
    b = Binding(
        config.account_id,
        config.dot_id,
        config.room_id,
        tuple(members[0]),
        tuple(members[1]),
        "DOT",
    )
    s.pin(b)
    s.recover()
    from .build_info import runtime_build
    s.put("running_build", runtime_build())
    s.put("room_scan_stats", {})
    s.put("connection_stats", {})
    s.put("probe_session", {
        "start": s.clock(),
        "inbound_row": s.db.execute("SELECT coalesce(max(rowid),0) FROM messages").fetchone()[0],
        "channel": "default" if config.channel_version == DEFAULT_CHANNEL_VERSION else
                   "legacy" if config.channel_version == "0.1.0" else "custom",
    })
    s.put("socket", False)
    # A persisted protocol stop is cleared by this startup's verified discovery and page read.
    stop = asyncio.Event()
    wake = asyncio.Event()
    send_wake, receive_wake = asyncio.Event(), asyncio.Event()
    media_wake, cards_wake = asyncio.Event(), asyncio.Event()
    s.on_enqueue = send_wake.set
    loop = asyncio.get_running_loop()
    force = True
    checked_room = False
    retry_until = 0
    last_sweep = 0
    last_active = None
    pending_room_event = False
    health = {"wx": time.monotonic(), "dot": time.monotonic()}
    reader = RoomReader(s, dot, b, inline_images=config.inline_images)
    inbox = Incoming(s, dot, b, config.window)
    out = Outgoing(
        s, dot, b, config.window, config.retention, backlog_policy=config.backlog_policy,
        client=IlinkClient(channel_version=config.channel_version),
        reply_window_seconds=config.reply_window_seconds, push_budget=config.push_budget,
    )
    reader.on_wake = wake.set
    out.media_wake = send_wake.set
    out.push.instant_first = config.instant_first_push
    keep = Keepalive(s, config)

    def connection():
        return stack.enter_context(closing(NativeStore(state)))

    credentials = s.get_binding()

    def presence_route():
        binding = s._binding()
        if (not binding["enabled"] or binding["status"] != "ready" or s.get("paused")
                or s.get("protocol_stop") or s.get("dot_error") in ("auth_required", "account_changed")
                or max(s.get("wx_retry", 0), binding["send_retry_at"]) > s.clock()):
            return None
        ctx = out.route()
        if (not ctx or s.clock() - ctx["created_at"] >= config.window
                or s.get("closed_context") == digest(ctx["context_token"])):
            return None
        return credentials, ctx["context_token"]

    presence = Presence(out.client, presence_route, enabled=config.typing, event=s.event)
    out.on_complete = presence.complete

    def owner_received():
        presence.activity(owner=True)
        receive_wake.set()
        media_wake.set()
        send_wake.set()
        event(b.room_id, "inbound")

    poller = WeixinWorker(connection(), out.client,
                          on_received=lambda ids: loop.call_soon_threadsafe(owner_received))
    media = MediaWorker(connection(), max_file_bytes=config.inbound_file_bytes)
    direct = NotificationDispatch(connection(), out.client)

    def resync():
        nonlocal force
        force = True
        wake.set()

    def event(room, kind):
        nonlocal last_active, pending_room_event
        if room == b.room_id:
            last_active = time.monotonic()
            if kind != "inbound":
                pending_room_event = True
            wake.set()

    last_heartbeat = None
    card_refresh_pending = False

    def signal_event(room, kind, payload):
        nonlocal last_heartbeat, card_refresh_pending
        if room != reader.b.room_id:
            return
        message = payload.get("message")
        message = message if isinstance(message, dict) else {}
        if kind == "calpico-is-responding-heartbeat":
            source = payload.get("source")
            if not isinstance(source, dict) or source.get("account_user_id") not in reader.b.dot_members:
                return
            now = time.monotonic()
            previous = s.get("probe_heartbeat", {})
            fields = sorted({"room_id", "source", "timestamp", "typing"}.intersection(payload))
            fields.append("source.account_user_id")
            if "role" in source:
                fields.append("source.role")
            s.put("probe_heartbeat", {
                "count": previous.get("count", 0) + 1, "fields": fields,
                "interval_seconds": None if last_heartbeat is None else now - last_heartbeat,
            })
            last_heartbeat = now
            stamp = timestamp_of(payload, "timestamp")
            server_now = s.clock() + (getattr(dot, "clock_offset", None) or 0)
            ttl = 10 if stamp is None else min(10, stamp + 10 - server_now)
            if payload.get("typing") is False or ttl <= 0:
                presence.stop(presence.source)
            else:
                presence.activity(ttl=ttl)
        elif kind == "calpico-message-add" and message.get("account_user_id") in reader.b.dot_members:
            mid = message.get("id")
            if isinstance(mid, str) and 0 < len(mid) <= 256:
                if len(s.room_signals) >= 128:
                    s.room_signals.pop(next(iter(s.room_signals)))
                if mid not in s.room_signals and checked_room and not s.get("protocol_stop"):
                    reader.prioritize(mid)
                s.room_signals.setdefault(mid, s.clock())
            presence.stop(mid)
        elif kind == "calpico-message-task-associated" or (
            kind == "calpico-message-update"
            and ("linked_tasks" in payload or "linked_tasks" in message or (
                isinstance(message.get("content"), dict) and "linked_tasks" in message["content"]
            ))
        ):
            card_refresh_pending = True
            cards_wake.set()

    live = DotLive(dot, event, resync)
    live.on_signal = signal_event

    def fault(code):
        if code == "auth_required":
            alerts.update(s, "dot_login", True)
        elif code == "dot_unavailable":
            alerts.update(s, "dot_poll", True)
        if s.get("dot_error") != code:
            with s._transaction():
                s.put("dot_error", code)
                s.event(code)
                if code in ("account_changed", "dot_protocol_changed"):
                    s.notice(
                        "dot-error:" + code + ":" + str(int(s.clock())),
                        "DOT 接口或房间绑定发生变化，房间收发已暂停，请查看 status。",
                    )

    async def room_loop():
        nonlocal force, checked_room, retry_until, last_sweep, last_active
        nonlocal pending_room_event, card_refresh_pending
        failures = 0
        while not stop.is_set():
            wake.clear()
            read_for_event, pending_room_event = pending_room_event, False
            health["dot"] = time.monotonic()
            try:
                if not checked_room:
                    verified = await discover(dot, auth, config)
                    # Track legitimate membership changes only after rediscovering the pinned room.
                    reader.b = inbox.b = out.b = verified
                    s.put("members", [verified.dot_members, verified.human_members])
                sweep = force or time.monotonic() - last_sweep >= 1800
                force = False
                previous_head = s.get("head")
                await reader.read_live(full=sweep)
                if not checked_room:
                    receive_wake.set()
                    cards_wake.set()
                checked_room = True
                if card_refresh_pending or s.db.execute("SELECT 1 FROM native_cards WHERE stage='new' LIMIT 1").fetchone():
                    cards_wake.set()
                    card_refresh_pending = False
                offset = getattr(dot, "clock_offset", None)
                if offset is not None:
                    s.put("dot_clock_offset", offset)
                    s.put("dot_clock_samples", len(dot.clock_samples))
                head_changed = s.get("head") != previous_head
                if head_changed:
                    last_active = time.monotonic()
                if sweep:
                    s.prune_sent_references(config.retention)
                    last_sweep = time.monotonic()
                if s.get("dot_error") != "dot_protocol_changed" or not s.get(
                    "protocol_stop"
                ):
                    s.put("dot_error", None)
                    alerts.update(s, "dot_login", False)
                    alerts.update(s, "dot_poll", False)
                if s.get("protocol_stop"):
                    return
                retry_until = 0
                failures = 0
                waiting = s.db.execute(
                    """SELECT id,state,observed FROM native_seen WHERE state IN ('observing','streaming')
                       ORDER BY observed LIMIT 1"""
                ).fetchone()
                if waiting:
                    presence.activity(source=waiting["id"])
                active_window = ROOM_ACTIVE_WINDOW if live.connected else 900
                active = last_active is not None and time.monotonic() - last_active < active_window
                delay = 2 if active or waiting else ROOM_IDLE_RECHECK
                if waiting:
                    delay = next_observation(s, delay)
                if read_for_event and not head_changed and not waiting:
                    # The socket notification can precede visibility in the room read.
                    delay = 1
            except (
                AuthRequired,
                AccountChanged,
                DotProtocolError,
                NetworkError,
                AuthUnavailable,
                DotError,
            ) as exc:
                checked_room = False
                if isinstance(exc, DotProtocolError):
                    s.put("protocol_stop", True)
                    fault("dot_protocol_changed")
                    return
                code = (
                    "auth_required"
                    if isinstance(exc, AuthRequired)
                    else "account_changed"
                    if isinstance(exc, AccountChanged)
                    else "dot_unavailable"
                )
                fault(code)
                failures += 1
                delay = min(120, 2 ** min(failures, 7))
                retry_until = time.monotonic() + delay
            try:
                await asyncio.wait_for(wake.wait(), delay)
                if retry_until > time.monotonic():
                    await asyncio.sleep(retry_until - time.monotonic())
            except asyncio.TimeoutError:
                pass

    async def worker_tick(action):
        # These workers commit SQLite state on their own connection. Let an
        # in-flight call finish after network cancellation before closing it.
        task = asyncio.create_task(asyncio.to_thread(action))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise

    async def wx_loop():
        while not stop.is_set():
            health["wx"] = time.monotonic()
            success = await worker_tick(poller.poll_once)
            if success:
                s.put("wx_ok", s.clock())
                s.put("wx_error", None)
                alerts.update(s, "wx_poll", False)
                alerts.update(s, "wx_login", False)
            else:
                binding = s.get_binding()
                code = (binding or {}).get("last_error") or "weixin_unavailable"
                auth_error = code == "auth_required"
                report = alerts.update(s, "wx_login" if auth_error else "wx_poll", True)
                if report and sys.platform == "darwin":
                    try:
                        text = "请重新扫码登录微信" if auth_error else "微信轮询已连续失败 10 分钟"
                        await asyncio.create_subprocess_exec(
                            "/usr/bin/osascript", "-e",
                            f'display notification "{text}" with title "wechat2dot"',
                        )
                    except OSError:
                        s.event("desktop_notification_failed")
                s.put("wx_error", code)
            # Long polls already pace the loop. Bound rapid empty responses.
            elapsed = time.monotonic() - health['wx']
            await asyncio.sleep(max(0, 0.1 - elapsed) if success else 5)

    async def wait_event(trigger, seconds):
        try:
            async with asyncio.timeout(seconds):
                await trigger.wait()
        except TimeoutError:
            pass

    async def lifecycle(started):
        try:
            await asyncio.to_thread(out.client.notify_lifecycle, credentials, started=started)
        except Exception:
            s.event("notify_start_failed" if started else "notify_stop_failed")

    async def download_media():
        while not stop.is_set():
            media_wake.clear()
            progressed = await worker_tick(media.tick)
            if progressed:
                receive_wake.set()
            else:
                await wait_event(media_wake, 5)

    async def receive():
        if (
            checked_room
            and retry_until <= time.monotonic()
            and not s.get("protocol_stop")
        ):
            return await inbox.tick(reader.read)
        else:
            s.accept_incoming()
            await local_commands()

    async def ship():
        worked = False
        if not s.get("protocol_stop") or s.db.execute(
            "SELECT 1 FROM native_out WHERE priority<1 AND state='queued'"
        ).fetchone():
            worked = await out.tick()
        if not worked and not s.get("paused") and not s.get("closed_context"):
            worked = await worker_tick(direct.tick)
        return worked

    async def cards():
        if checked_room and not s.get("dot_error") and not s.get("protocol_stop"):
            await update_cards(s, dot, reader.b)

    async def transfer(step, trigger):
        nonlocal checked_room
        while not stop.is_set():
            trigger.clear()
            worked = False
            try:
                worked = await step()
            except DotProtocolError:
                fault("dot_protocol_changed")
                s.put("protocol_stop", True)
            except (AuthRequired, AccountChanged) as exc:
                checked_room = False
                fault(
                    "auth_required"
                    if isinstance(exc, AuthRequired)
                    else "account_changed"
                )
                resync()
            except (DotError, AuthUnavailable, NetworkError):
                await asyncio.sleep(3)
            if presence.started is not None and not presence_route():
                presence.stop()
            if worked and step == ship:
                # Never let a wakeup bypass the minimum spacing between fragments.
                await asyncio.sleep(0.1)
            elif not worked:
                delay = 1
                if step == cards:
                    running = s.db.execute(
                        "SELECT 1 FROM native_cards WHERE stage IN ('new','running') LIMIT 1"
                    ).fetchone()
                    delay = 10 if running else 30
                await wait_event(trigger, delay)

    async def local_commands():
        for row in (
            s.db.execute("""SELECT i.mid,m.text FROM native_in i JOIN messages m ON m.id=i.mid
                                  WHERE i.state='queued' ORDER BY m.rowid""").fetchall()
        ):
            if row["text"].strip().lower() in (
                "/ping", "/debug", "/w2d-speed",
                "/help",
                "/status",
                "/resume",
                "/pause",
            ):
                await inbox.command(row["mid"], row["text"])

    async def housekeeping():
        ping_due = 0
        while not stop.is_set():
            s.put("heartbeat", s.clock())
            s.put("probe_runtime_tick", s.clock())
            s.put("socket", live.connected)
            if hasattr(out.client, "connection_stats"):
                s.put("connection_stats", out.client.connection_stats())
            if time.monotonic() - health["wx"] > 300 or (
                not s.get("protocol_stop") and time.monotonic() - health["dot"] > 300
            ):
                raise RuntimeError("worker_watchdog")
            if time.monotonic() >= ping_due:
                ping_due = time.monotonic() + 30
                from .sync.delivery import expire
                expire(s)
                await keep.tick()
                s.db.execute("DELETE FROM native_direct WHERE at<?", (s.clock() - 600,))
            atomic_file(
                root / "status.json",
                json.dumps(s.status(config.window), ensure_ascii=False),
            )
            await asyncio.sleep(5)

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
    s.put("protocol_stop", False)
    jobs = [
        asyncio.create_task(room_loop()),
        asyncio.create_task(wx_loop()),
        asyncio.create_task(download_media()),
        asyncio.create_task(transfer(receive, receive_wake)),
        asyncio.create_task(transfer(ship, send_wake)),
        asyncio.create_task(transfer(cards, cards_wake)),
        asyncio.create_task(presence.run()),
        asyncio.create_task(lifecycle(True)),
        asyncio.create_task(housekeeping()),
        asyncio.create_task(live.run()),
    ]
    waiter = asyncio.create_task(stop.wait())
    try:
        live_jobs = set(jobs)
        while not waiter.done() and live_jobs:
            done, _ = await asyncio.wait(
                live_jobs | {waiter}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in done - {waiter}:
                live_jobs.remove(task)
                task.result()
    finally:
        stop.set()
        out.client.cancel()
        cancel_all()
        for task in [waiter, *jobs]:
            task.cancel()
        cleanup = asyncio.gather(presence.close(), lifecycle(False))
        try:
            await asyncio.wait_for(cleanup, 3)
        except TimeoutError:
            s.event("lifecycle_cleanup_timeout")
        await asyncio.gather(waiter, *jobs, return_exceptions=True)
        s.on_enqueue = None
        await asyncio.gather(reader.close(), out.close())
        await http.close()
        s.put("socket", False)
        s.put("heartbeat", 0)
        s.put("probe_runtime_tick", 0)
        atomic_file(
            root / "status.json",
            json.dumps(s.status(config.window), ensure_ascii=False),
        )


def run(root):
    from pathlib import Path
    from .migrate import source_fingerprint

    config = Config.load(root)
    if config.mode != "native":
        raise ValueError("official_mode_selected")
    with ExitStack() as stack:
        s = stack.enter_context(closing(NativeStore(root / "state")))
        for directory in dict.fromkeys(
            [s.directory, *([Path(config.legacy_state)] if config.legacy_state else [])]
        ):
            stack.enter_context(acquire_lock(directory / "worker.lock"))
        b = s.get_binding()
        if not b:
            raise ValueError("wechat_login_required")
        lock_name = "account-" + hashlib.sha256(b["id"].encode()).hexdigest() + ".lock"
        for directory in dict.fromkeys(
            [
                private_directory(root / "locks"),
                *(
                    []
                    if Path("/.dockerenv").exists()
                    else [Path.home() / ".local/state/wechat-dot-bridge/locks"]
                ),
                *([Path(config.old_locks)] if config.old_locks else []),
            ]
        ):
            stack.enter_context(acquire_lock(directory / lock_name))
        if config.legacy_state and source_fingerprint(
            Path(config.legacy_state)
        ) != s.get("migration_fingerprint"):
            raise ValueError("legacy_state_changed_since_migration")
        if sys.platform == "darwin" and config.caffeinate:
            import subprocess

            proc = subprocess.Popen(
                ["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())]
            )
            stack.callback(proc.terminate)
        asyncio.run(service_loop(root, config, s, stack))
