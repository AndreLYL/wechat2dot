"""Native adapter over the existing Tencent iLink poll, media and verified send transport."""

import asyncio
import json
import time

from wechat_dot_bridge.errors import BridgeError
from wechat_dot_bridge.media import MediaWorker, safe_name
from wechat_dot_bridge.net_transport import NetworkFailure
from wechat_dot_bridge.transport import IlinkClient, TransientPreSendError, WeixinWorker, _application_error
from wechat2dot.dot.auth import AuthRequired
from wechat2dot.dot.http import FileTooLarge, FileUnavailable, NetworkError
from wechat2dot.dot.client import AccountChanged, DotError, DotProtocolError
from wechat_dot_bridge.message_format import reference_id
from .sync import delivery, latency
from .sync.store import digest
from .sync.inline_images import download_image
from .sync.probes import PROBE_SOURCE, PROBE_TTL
from .sync.push import PushQueue, refresh_notifications, reserve_notification


class Outgoing:
    def __init__(
        self, store, dot, binding, window=86400, retention=7 * 86400, client=None, *,
        backlog_policy="replay", reply_window_seconds=600, push_budget=None,
    ):
        self.s, self.dot, self.b = store, dot, binding
        self.window, self.retention = window, retention
        self.backlog_policy = backlog_policy
        self.push = PushQueue(store, reply_window_seconds, push_budget)
        store.put("send_window_seconds", window)
        self.client = client or IlinkClient()
        self.media_wake = None
        self._media_task = self._media_identity = None
        self._block_reason = store.get("outbox_block", {}).get("reason")

    def route(self):
        owner = self.s._binding()
        return self.s._notification_context(owner)

    def close_window(self, context, *, after_send=False):
        s = self.s
        token = digest(context["context_token"]) if context else "missing"
        if s.get("closed_context") != token:
            s.put("closed_context", token)
            s.put("closed_route", context["context_id"] if context else None)
        if after_send and self.backlog_policy == "archive":
            current = self.route()
            if current and current["context_token"] != context["context_token"]:
                # The poller renewed the route during send. Classify queued rows
                # at recovery so replies from the new window are not archived.
                return
        s.db.execute("UPDATE native_out SET state='waiting_context' WHERE state='queued'")

    def archive_backlog(self, context):
        s = self.s
        # Several owner messages can arrive before the sender runs. Use the first
        # usable new context so replies to the first message are still delivered.
        # a3 stored only the token digest. Without an old route row, err on the
        # side of delivering unclassified replies and archive known waiting rows.
        first = s.db.execute(
            """SELECT min(m.created_at) FROM messages m LEFT JOIN messages old ON old.id=?
               WHERE m.account=? AND m.peer=?
                 AND m.rowid>coalesce(old.rowid,0)
                 AND m.context_token IS NOT NULL AND m.context_token IS NOT old.context_token
                 AND m.created_at>=coalesce(old.created_at,0) AND m.created_at>?""",
            (s.get("closed_route"), context["account"], context["peer"], s.clock() - self.window),
        ).fetchone()[0]
        cutoff = max(s.get("archive_before", 0), first or context["created_at"])
        s.put("archive_before", cutoff)
        s.db.execute(
            """UPDATE native_out SET state='archived',body='null',retry=0
               WHERE priority=1 AND (state='waiting_context' OR (state='queued' AND stamp<?))""",
            (cutoff,),
        )
        s.db.execute(
            """UPDATE native_out SET state='archived',body='null',retry=0
               WHERE priority=1 AND state='queued' AND source IN
                   (SELECT source FROM native_out WHERE state='archived')"""
        )
        # An unsent catch-up summary from a previous replay window is obsolete.
        s.db.execute(
            """UPDATE native_out SET state='expired',body='null'
               WHERE priority=-1 AND state IN ('queued','waiting_context') AND source LIKE 'catchup:%'"""
        )

    def refresh_window(self, context):
        s = self.s
        now = s.clock()
        token = digest(context["context_token"]) if context else "missing"
        age = now - context["created_at"] if context else self.window
        closed = s.get("closed_context")
        limited_route = s.get("push_limited_route") if closed else None
        fresh_after_push_limit = (
            limited_route is not None and limited_route == s.get("closed_route")
            and context and context["context_id"] != limited_route
        )
        if age >= self.window or (closed == token and not fresh_after_push_limit):
            self.close_window(context)
            return False
        if closed and self.backlog_policy == "archive":
            self.archive_backlog(context)
        if closed:
            count, first, last = (
                s.db.execute("""SELECT count(DISTINCT source),min(stamp),max(stamp)
                 FROM native_out WHERE state='waiting_context' AND priority=1""").fetchone()
            )
            expired = s.db.execute(
                """SELECT count(DISTINCT source) FROM native_out
                  WHERE state='waiting_context' AND priority=1 AND stamp<?""",
                (now - self.retention,),
            ).fetchone()[0]
            s.db.execute(
                """UPDATE native_out SET state='expired',body='null' WHERE state='waiting_context'
                            AND stamp<?""",
                (now - self.retention,),
            )
            s.db.execute(
                "UPDATE native_out SET state='queued',retry=0 WHERE state='waiting_context'"
            )
            s.put("closed_context", None)
            s.put("closed_route", None)
            if count:
                from datetime import datetime

                fmt = (
                    lambda t: datetime.fromtimestamp(t)
                    .astimezone()
                    .strftime("%m-%d %H:%M")
                )
                s.notice(
                    "catchup:" + token,
                    f"你离开期间 DOT 发了 {count} 条（{fmt(first)} 至 {fmt(last)}）。超过保留期 {expired} 条。",
                    -1,
                )
                s.event("catchup_summary")
        return True

    async def close(self):
        if self._media_task is not None:
            self._media_task.cancel()
            await asyncio.gather(self._media_task, return_exceptions=True)
            self._media_task = None
            self._media_identity = None

    def _block(self, reason):
        """Only write state changes. Never include message IDs or addresses."""
        if reason == self._block_reason:
            return
        stats = self.s.get("outbox_block", {})
        counts = stats.get("counts", {})
        if reason is not None:
            counts[reason] = counts.get(reason, 0) + 1
        self.s.put("outbox_block", {
            "reason": reason, "since": self.s.clock() if reason else None,
            "counts": counts,
        })
        self._block_reason = reason

    async def _download(self, row, body):
        if row["kind"] == "inline_image":
            dns = getattr(getattr(self.dot, "http", None), "dns", "system")
            return await asyncio.to_thread(download_image, body["url"], dns=dns)
        data, name, mime = await self.dot.download_file(
            self.b.room_id, body["file_id"], self.b.account_id
        )
        if not mime or mime.lower() == "application/octet-stream":
            mime = body.get("mime")
        media_type = (mime or "").partition("/")[0].lower()
        return {
            "data": data,
            "name": safe_name(name or body["name"]),
            "kind": media_type if media_type in {"image", "video"} else "file",
        }

    def _identity(self, binding, row):
        return (binding["id"], binding["owner"], row["id"], row["body"], self.b)

    async def _prepare_media(self, binding, row, body):
        if not self.media_wake:
            return await self._download(row, body)
        if self._media_task is None:
            # Keep one bounded download, never a parallel WeChat write. Give a
            # quick download first refusal before considering unrelated text.
            self._media_identity = self._identity(binding, row)
            self._media_task = asyncio.create_task(self._download(row, body))
            self._media_task.add_done_callback(lambda _: self.media_wake())
            await asyncio.wait([self._media_task], timeout=0.25)
        if not self._media_task.done():
            return None
        task, self._media_task = self._media_task, None
        self._media_identity = None
        return task.result()

    def _next(self, paused, now):
        # Retain all ordering barriers except an independent, unsent attachment
        # still being downloaded or waiting for download retry. A sibling part
        # can never pass its predecessor, even across restart.
        rows = self.s.db.execute(
            """SELECT o.* FROM native_out o WHERE o.state='queued'
            AND (o.priority<1 OR ?=0) AND (o.priority>=0 OR ?=0)
            AND NOT EXISTS (SELECT 1 FROM native_out prev WHERE prev.source=o.source
                AND prev.part<o.part AND prev.state IN ('queued','sending','waiting_context'))
            ORDER BY o.priority,o.stamp,o.source,o.part""",
            (paused or bool(self.s.get("protocol_stop")), paused),
        )
        reason = None
        for row in rows:
            if row["kind"] in ("file", "inline_image"):
                if row["attempts"] == 0 and row["retry"] > now:
                    reason = "attachment_retry"
                    continue
                if self._media_task is not None and (
                    self._media_identity[2] != row["id"] or not self._media_task.done()
                ):
                    reason = "attachment_download"
                    if not row["attempts"]:
                        continue
                    break
            if row["retry"] > now:
                reason = "send_retry" if row["attempts"] else "push_merge"
                break
            if row["priority"] == 1 and self.s.db.execute(
                """SELECT 1 FROM native_seen WHERE state IN ('observing','streaming')
                   AND stamp>=? AND stamp<? LIMIT 1""",
                (self.s.get("archive_before", 0), row["stamp"]),
            ).fetchone():
                reason = "prior_unfinished"
                break
            self._block(reason)
            return row
        self._block(reason)
        return None

    async def tick(self):
        s, now = self.s, self.s.clock()
        binding = s.get_binding()
        if not binding or not binding["enabled"] or binding["status"] != "ready":
            await self.close()
            return False
        if self._media_task is not None:
            media = s.db.execute(
                "SELECT id,body FROM native_out WHERE id=? AND state='queued'",
                (self._media_identity[2],),
            ).fetchone()
            if (not media or self._identity(binding, media) != self._media_identity
                    or s.get("paused") or s.get("protocol_stop")):
                await self.close()
            elif self._media_task.done() and isinstance(
                self._media_task.exception(), (AccountChanged, DotProtocolError, AuthRequired)
            ):
                task, self._media_task = self._media_task, None
                self._media_identity = None
                task.result()
        with s._transaction():
            ctx = self.route()
            if not self.refresh_window(ctx):
                self._block("context")
                return False
            if max(s.get("wx_retry", 0), binding.get("send_retry_at", 0)) > now:
                self._block("wechat_cooldown")
                return False
            self.push.refresh(ctx)
            row = self._next(bool(s.get("paused")), now)
            if not row:
                return False
            if row["kind"] == "text" and row["part"] == 0 and row["priority"] == 1:
                text_record = s.db.execute(
                    "SELECT digest FROM native_text WHERE source=?", (row["source"],)
                ).fetchone()
                if text_record and any(
                    digest(r[0]) == text_record[0]
                    for r in s.db.execute(
                        "SELECT text FROM native_direct WHERE at BETWEEN ? AND ?",
                        (now - 600, now),
                    )
                ):
                    s.db.execute(
                        "UPDATE native_out SET state='accepted',body='null' WHERE source=? AND kind='text' AND state='queued'",
                        (row["source"],),
                    )
                    s.event("direct_notification_matched", row["source"])
                    return True
            push = self.push.is_push(row, ctx, now)
            probe = row["source"].startswith(PROBE_SOURCE)
            if probe and (row["attempts"] or now - row["stamp"] >= PROBE_TTL or push):
                s.db.execute("UPDATE native_out SET state='expired',body='null' WHERE id=?", (row["id"],))
                return True
            group = self.push.prepare(row, ctx, now)
            if not group:
                # A timer, held row or freshly enqueued reminder changed the next claim.
                return True
        body = json.loads(row["body"])
        if len(group) > 1:
            body = "\n\n".join(json.loads(part["body"]) for part in group)
        reply = {
            "client_id": row["id"],
            "peer": binding["owner"],
            "context_token": ctx["context_token"],
        }
        if row["kind"] in ("inline_image", "file"):
            try:
                attachment = await self._prepare_media(binding, row, body)
                if attachment is None:
                    self._block("attachment_download")
                    return True
                reply["attachment"] = attachment
            except NetworkFailure:
                with s._transaction():
                    s.db.execute(
                        "UPDATE native_out SET state='skipped',body='null' WHERE id=? AND state='queued'",
                        (row["id"],),
                    )
                    s.event("inline_image_unavailable", row["id"])
                return True
            except (FileTooLarge, FileUnavailable) as exc:
                with s._transaction():
                    if not s.db.execute(
                        "UPDATE native_out SET state='failed' WHERE id=? AND state='queued'",
                        (row["id"],),
                    ).rowcount:
                        return True
                    s.event(
                        "file_too_large"
                        if isinstance(exc, FileTooLarge)
                        else "file_unavailable",
                        row["id"],
                    )
                    s.notice(
                        "file-limit:" + row["id"],
                        "DOT 的附件超过 20 MiB，请在主对话查看。"
                        if isinstance(exc, FileTooLarge)
                        else "DOT 附件已无法下载，请在主对话查看。",
                    )
                return True
            except (AccountChanged, DotProtocolError):
                raise
            except (NetworkError, DotError):
                s.event("dot_attachment_retry", row["id"])
                s.db.execute(
                    "UPDATE native_out SET retry=? WHERE id=? AND state='queued'",
                    (s.clock() + 30, row["id"]),
                )
                return True
        else:
            reply["text"] = body
        with s._transaction():
            claim_at = s.clock()
            current_binding = s.get_binding()
            if (not current_binding or not current_binding["enabled"] or current_binding["status"] != "ready"
                    or (binding["id"], binding["owner"]) != (current_binding["id"], current_binding["owner"])):
                return False
            binding = current_binding
            current = self.route()
            if probe and (s.clock() - row["stamp"] >= PROBE_TTL or s.get("paused")
                          or s.get("protocol_stop") or s.get("closed_context")):
                s.db.execute("UPDATE native_out SET state='expired',body='null' WHERE id=? AND state='queued'",
                             (row["id"],))
                return True
            if not self.refresh_window(current):
                return False
            if (current["context_id"] != ctx["context_id"] or current["context_token"] != ctx["context_token"]
                    or self.push.is_push(row, current, claim_at) != push):
                return True
            paused = s.get("paused")
            if (max(s.get("wx_retry", 0), binding["send_retry_at"]) > claim_at
                    or (row["priority"] == 1 and (paused or s.get("protocol_stop")))
                    or (row["priority"] < 0 and paused)):
                return False
            fresh = s.db.execute("SELECT * FROM native_out WHERE id=?", (row["id"],)).fetchone()
            if not fresh or fresh["state"] != "queued" or fresh["retry"] > claim_at:
                return False
            if fresh["body"] != row["body"]:
                return True
            # A notification can reserve the last allowance while a file is downloading.
            # Recheck and reserve in this same write transaction.
            if push and self.push.prepare(fresh, current, claim_at) != group:
                return True
            changed = s.db.execute(
                """UPDATE native_out SET state='sending',attempts=attempts+1
                       WHERE id=? AND state='queued'""",
                (row["id"],),
            ).rowcount
            if not changed:
                return False
            latency.claimed(s, group, push, claim_at)
            if push:
                self.push.reserve(group, s.clock())
            s.db.execute(
                "INSERT OR REPLACE INTO native_delivery(out_id,client_id,sent_at) VALUES(?,?,?)",
                (row["id"], reply["client_id"], s.clock()),
            )
        response = {}
        transient_pre_send = False
        delay, http, ret = 0, None, None
        started = time.monotonic()
        try:
            response = await asyncio.to_thread(self.client.send, binding, reply)
            completed = time.monotonic()
            error = _application_error(response, sendmessage=True)
            response = response if isinstance(response, dict) else {}
            http, ret = 200, response.get("ret", response.get("errcode"))
        except BridgeError as e:
            completed = time.monotonic()
            transient_pre_send = isinstance(e, TransientPreSendError)
            error = e.code
            http, delay = getattr(e, "http_status", None), getattr(e, "retry_delay", 0)
        now = s.clock()
        age = max(0, now - ctx["created_at"])
        with s._transaction():
            retry = 0
            server_id = reference_id(response.get("message_id")) if not error else None
            if probe and http == 200 and not error and server_id:
                s.event("probe_http_receipt", row["id"])
            echoed = s.db.execute("SELECT echo_at FROM native_delivery WHERE out_id=?", (row["id"],)).fetchone()[0]
            if echoed is not None or (not error and server_id):
                state = "accepted"
            elif not error:
                state, error = "uncertain", "missing_message_id"
            elif push and error == "possible_context_expired":
                state = "waiting_context"
                self.close_window(ctx, after_send=True)
            elif error == "context_required" or (
                error == "possible_context_expired" and (age > 3600 or row["attempts"] >= 2)
            ):
                state = "waiting_context"
                self.close_window(ctx, after_send=True)
            elif transient_pre_send:
                state = "queued" if row["attempts"] < 2 else "failed"
                if state == "queued":
                    retry = s.clock() + (1 if row["attempts"] == 0 else 60)
            elif error in (
                "http_rate_limited",
                "rate_limited",
                "possible_context_expired",
                "dns_rejected",
            ):
                limited = error in ("http_rate_limited", "rate_limited")
                if limited:
                    state = (
                        "queued" if now < row["stamp"] + self.retention else "expired"
                    )
                else:
                    state = "queued" if row["attempts"] < 2 else "failed"
                retry = now + max(delay or 0, 30 * (2 ** min(2, row["attempts"])))
                if error in ("http_rate_limited", "rate_limited"):
                    s.put("wx_retry", retry)
                    s.db.execute(
                        "UPDATE binding SET send_retry_at=max(send_retry_at,?)",
                        (retry,),
                    )
            elif error == "auth_required":
                state = "queued"
                s.put("wx_error", "auth_required")
                s.db.execute(
                    "UPDATE binding SET status='auth_required',last_error='auth_required',enabled=0"
                )
            else:
                state = (
                    "uncertain"
                    if error
                    in (
                        "network_error",
                        "network_timeout",
                        "response_invalid",
                        "network_cancelled",
                        "response_too_large",
                    )
                    else "failed"
                )
            if (
                state in ("accepted", "waiting_context", "uncertain")
                or error == "possible_context_expired"
            ):
                s.put(
                    "last_send_evidence",
                    {
                        "http": http,
                        "ret": ret,
                        "age_seconds": int(age),
                        "result": state,
                    },
                )
            s.db.execute(
                "UPDATE native_out SET state=?,retry=?,body=CASE WHEN ?='accepted' THEN 'null' ELSE body END WHERE id=?",
                (state, retry, state, row["id"]),
            )
            if push:
                self.push.settle(group, ctx, error, state)
            if state in ("accepted", "uncertain"):
                s.db.execute(
                    "UPDATE native_delivery SET message_id=coalesce(message_id,?),response_at=?, rtt=? WHERE out_id=?",
                    (server_id, now if http == 200 else None, completed - started if row["kind"] == "text" else None, row["id"]),
                )
                if state == "accepted" and echoed is None:
                    delivery.accepted(s, row, now)
            else:
                s.db.execute("DELETE FROM native_delivery WHERE out_id=?", (row["id"],))
            if error:
                s.event(error, row["id"])
            if state == "accepted":
                source = row["source"] if row["priority"] == 1 and len(group) == 1 else None
                s.remember_sent_reference(binding, source, {"message_id": server_id}, reply)
        if getattr(self, "on_complete", None) and row["priority"] == 1 and not s.db.execute(
            "SELECT 1 FROM native_out WHERE source=? AND state IN ('queued','sending','waiting_context') LIMIT 1",
            (row["source"],),
        ).fetchone():
            self.on_complete(row["source"])
        return True


class NotificationDispatch:
    """Consume only opted-in MCP notifications. An old Events reply must never be sent in native mode."""

    def __init__(self, store, client):
        self.worker = WeixinWorker(self, self)
        self.client = client
        self.store = store
        self.binding = None

    def get_binding(self):
        self.binding = self.store.get_binding()
        return self.binding

    def claim_notification(self):
        s = self.store
        with s._transaction():
            bound = s._binding()
            if (not self.binding or (bound["id"], bound["owner"]) !=
                    (self.binding["id"], self.binding["owner"])):
                return None
            now = s.clock()
            ctx = s._notification_context(bound)
            if (not ctx or s.get("paused") or s.get("closed_context")
                    or s.get("wx_retry", 0) > now
                    or now - ctx["created_at"] >= s.get("send_window_seconds", 86400)):
                return None
            refresh_notifications(s)
            claim = s._claim_notification()
            if not claim:
                return None
            if s.db.execute(
                "SELECT 1 FROM native_text WHERE digest=? AND accepted_at BETWEEN ? AND ?",
                (digest(claim["text"]), now - 600, now),
            ).fetchone():
                s.db.execute(
                    """UPDATE notifications SET status='accepted',error=NULL,attempts=attempts-1
                             WHERE id=? AND status='sending'""",
                    (claim["notification_id"],),
                )
                s.event("mirror_already_accepted", claim["notification_id"])
                return None
            if reserve_notification(s, claim):
                return claim
        return None

    def send(self, binding, reply):
        start = time.monotonic()
        response = self.client.send(binding, reply)
        elapsed = time.monotonic() - start
        s, mid = self.store, reply["notification_id"]
        error = _application_error(response, sendmessage=True)
        with s._transaction():
            if error == "possible_context_expired" and s.db.execute(
                "SELECT 1 FROM native_push_log WHERE out_id=?", (mid,)
            ).fetchone():
                route = s.db.execute("SELECT context_id FROM notifications WHERE id=?", (mid,)).fetchone()[0]
                s.put("push_limited_route", route)
                s.db.execute("INSERT OR REPLACE INTO native_push_notice_hold VALUES(?,?)", (mid,route))
            sid = reference_id(response.get("message_id")) if isinstance(response, dict) else None
            if not error:
                s.db.execute("UPDATE native_delivery SET message_id=coalesce(message_id,?),response_at=?,rtt=? WHERE out_id=?",
                             (sid,s.clock(),elapsed,mid))
        if not error and not sid:
            raise BridgeError("response_invalid")
        return response

    def claim_send(self):
        return None

    def __getattr__(self, key):
        return getattr(self.store, key)

    def tick(self):
        return self.worker.send_once()


def workers(store):
    return WeixinWorker(store), MediaWorker(store)


class Presence:
    """Best-effort typing for the bound owner. All network work runs off-loop."""

    def __init__(self, client, route, *, enabled=True, clock=None, event=None):
        import time

        self.client, self.route = client, route
        self.enabled, self.clock = enabled, clock or time.monotonic
        self.event = event or (lambda code: None)
        self.wake = asyncio.Event()
        self.started = None
        self.until = self.next_refresh = self.disabled_until = 0
        self.failures = 0
        self.lit = None
        self.cache = {}
        self.lit_context = None
        self.source = None
        self.finished = None
        self.generation = 0
        self.hard_stopped = False
        self.closed = False

    def activity(self, *, ttl=30, source=None, owner=False):
        now = self.clock()
        if self.closed or not self.enabled or now < self.disabled_until or ttl <= 0:
            return
        if owner:
            self.finished = None
        if source and source == self.finished:
            return
        if self.hard_stopped and not owner and now <= self.until:
            self.until = now + ttl
            return
        self.hard_stopped = False
        if self.started is None:
            self.started = now
            self.next_refresh = now
            self.generation += 1
        if owner:
            self.source = None
            self.next_refresh = now
            self.generation += 1
        elif source:
            self.source = source
        self.until = now + ttl
        self.wake.set()

    def stop(self, source=None):
        if source:
            self.finished = source
        self.started = None
        self.source = None
        self.generation += 1
        self.wake.set()

    def complete(self, source):
        if self.started is not None and self.source in (None, source):
            self.stop(source)

    def _failure(self, exc):
        self.event("typing_failed")
        if getattr(exc, "code", None) in ("rate_limited", "http_rate_limited"):
            self.event("typing_rate_limited")
        self.failures += 1
        if self.failures >= 3:
            self.event("typing_breaker_open")
            self.disabled_until = self.clock() + 600
            self.failures = 0

    async def _clear(self, *, shutdown=False):
        if self.lit is None:
            return
        binding, ticket = self.lit
        try:
            if shutdown:
                await asyncio.to_thread(self.client.stop_typing, binding, ticket)
            else:
                await asyncio.to_thread(self.client.send_typing, binding, ticket, 2)
            self.event("typing_off_ok")
            self.failures = 0
        except Exception as exc:
            self._failure(exc)
        # Cancellation while the ordinary stop is in flight keeps its ticket
        # available for the bounded shutdown stop.
        self.lit = None
        self.lit_context = None

    async def update(self):
        """Apply one change and return the delay until the next deadline."""
        now = self.clock()
        if self.started is not None and now >= self.started + 300:
            self.hard_stopped = True
            self.stop()
        if self.started is not None and now >= self.until:
            self.stop()
        current = self.route() if self.started is not None else None
        if not current:
            if self.started is not None:
                self.stop()
            await self._clear()
            return None
        binding, context_token = current
        generation = self.generation
        if self.lit and self.lit_context != context_token:
            await self._clear()
            self.next_refresh = now
        if self.disabled_until > self.clock():
            self.stop()
            return None
        if generation != self.generation:
            return 0
        if now >= self.next_refresh:
            try:
                self.cache = {key: value for key, value in self.cache.items() if value[1] > now}
                if context_token not in self.cache:
                    ticket = await asyncio.to_thread(self.client.typing_ticket, binding, context_token)
                    if len(self.cache) >= 64:
                        self.cache.pop(next(iter(self.cache)))
                    self.cache[context_token] = (ticket, self.clock() + 540)
                ticket = self.cache[context_token][0]
                # The room may already have finished while getconfig was in flight.
                route = self.route()
                if (self.generation != generation or not route or route[1] != context_token
                        or self.clock() >= self.until):
                    return 0
                self.lit = binding, ticket
                self.lit_context = context_token
                await asyncio.to_thread(self.client.send_typing, binding, ticket, 1)
                self.event("typing_on_ok")
                self.failures = 0
            except Exception as exc:
                self._failure(exc)
                self.cache.pop(context_token, None)
                self.lit = None
                if generation == self.generation:
                    self.stop(self.source)
                return 0
            if generation == self.generation:
                self.next_refresh = self.clock() + 5
        if self.started is None:
            return 0
        return max(0, min(self.until, self.started + 300, self.next_refresh) - self.clock())

    async def run(self):
        while not self.closed:
            self.wake.clear()
            delay = await self.update()
            try:
                async with asyncio.timeout(delay):
                    await self.wake.wait()
            except TimeoutError:
                pass

    async def close(self):
        self.closed = True
        self.stop()
        self.cache.clear()
        await self._clear(shutdown=True)
