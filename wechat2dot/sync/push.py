"""Durable push accounting for the single native room sender."""

import json
import uuid
import math

from .route_clock import receipt

from wechat_dot_bridge.message_format import MAX_TEXT_BYTES, MAX_TEXT_CHARS


SCHEMA = """
CREATE TABLE IF NOT EXISTS native_push_log(
    out_id TEXT PRIMARY KEY REFERENCES native_out(id) ON DELETE CASCADE, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS native_push_notice_hold(
    id TEXT PRIMARY KEY REFERENCES notifications(id) ON DELETE CASCADE, route TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS native_notice_echo AFTER UPDATE OF state ON native_out
WHEN NEW.kind='notification' AND NEW.state='accepted'
BEGIN
    UPDATE notifications SET status='accepted',error=NULL WHERE id=NEW.id AND status='uncertain';
END;
CREATE TRIGGER IF NOT EXISTS native_notice_outcome AFTER UPDATE OF status ON notifications
WHEN OLD.status='sending' AND NEW.status!='sending'
 AND EXISTS(SELECT 1 FROM native_out WHERE id=NEW.id AND kind='notification')
BEGIN
    UPDATE native_out SET state=CASE NEW.status
        WHEN 'accepted' THEN 'accepted' WHEN 'uncertain' THEN 'uncertain' ELSE 'failed' END
      WHERE id=NEW.id AND state!='accepted';
    UPDATE notifications SET status='accepted',error=NULL WHERE id=NEW.id AND NEW.status!='accepted'
        AND EXISTS(SELECT 1 FROM native_out WHERE id=NEW.id AND state='accepted');
    DELETE FROM native_push_log WHERE out_id=NEW.id AND NEW.status NOT IN ('accepted','uncertain')
        AND NOT EXISTS(SELECT 1 FROM native_out WHERE id=NEW.id AND state='accepted');
    DELETE FROM native_delivery WHERE out_id=NEW.id AND NEW.status NOT IN ('accepted','uncertain')
        AND echo_at IS NULL;
END;
CREATE INDEX IF NOT EXISTS native_push_time ON native_push_log(at);
CREATE TABLE IF NOT EXISTS native_push_ready(
    out_id TEXT PRIMARY KEY REFERENCES native_out(id) ON DELETE CASCADE, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS native_push_hold(
    out_id TEXT PRIMARY KEY REFERENCES native_out(id) ON DELETE CASCADE,
    context_id TEXT NOT NULL, released_to TEXT);
CREATE TABLE IF NOT EXISTS native_push_member(
    member TEXT PRIMARY KEY REFERENCES native_out(id) ON DELETE CASCADE,
    leader TEXT NOT NULL REFERENCES native_out(id) ON DELETE CASCADE);
CREATE INDEX IF NOT EXISTS native_push_leader ON native_push_member(leader);
CREATE TRIGGER IF NOT EXISTS native_push_group_state AFTER UPDATE OF state ON native_out
WHEN NEW.state != OLD.state AND EXISTS(SELECT 1 FROM native_push_member WHERE leader=NEW.id)
BEGIN
    UPDATE native_out SET state=NEW.state,retry=NEW.retry,
        body=CASE WHEN NEW.state='accepted' THEN 'null' ELSE body END
      WHERE id IN (SELECT member FROM native_push_member WHERE leader=NEW.id);
    DELETE FROM native_push_member WHERE leader=NEW.id AND NEW.state NOT IN ('sending','uncertain','accepted');
END;
"""


def used(store, now):
    return store.db.execute(
        "SELECT count(*) FROM native_push_log WHERE at>?", (now - 86400,)
    ).fetchone()[0]


def remaining_budget(store, budget, now):
    return None if budget is None else max(0, budget - used(store, now))


class PushQueue:
    def __init__(self, store, reply_window_seconds, budget):
        self.s = store
        self.instant_first = False
        self.window = reply_window_seconds
        self.budget = budget
        store.put("push_budget", budget)
        store.put("reply_window_seconds", reply_window_seconds)

    def refresh(self, ctx):
        db = self.s.db
        route = ctx["context_id"]
        db.execute(
            """UPDATE native_push_hold SET released_to=? WHERE context_id!=?
                      AND released_to IS NULL""",
            (route, route),
        )
        db.execute(
            """UPDATE native_out SET state='queued',retry=0 WHERE state='waiting_context'
                      AND id IN (SELECT out_id FROM native_push_hold WHERE released_to=?)""",
            (route,),
        )
        if self.s.get("push_limited_route") not in (None, route):
            self.s.put("push_limited_route", None)
        # The reminder becomes obsolete once its recipient has answered.
        old = self.s.get("push_summary")
        if old and old[1] != route:
            db.execute(
                """UPDATE native_out SET state='expired',body='null' WHERE id=?
                          AND state IN ('queued','waiting_context')""",
                (old[0],),
            )
            self.s.put("push_summary", None)

    def is_push(self, row, ctx, now):
        if row["id"] == (self.s.get("push_summary") or [None])[0]:
            return True
        stamp = row["stamp"]
        offset = None
        if row["priority"] == 1:
            timing = self.s.db.execute(
                "SELECT clock_offset FROM native_latency WHERE source=?",
                (row["source"],),
            ).fetchone()
            if timing and timing[0] is not None and math.isfinite(timing[0]):
                offset = timing[0]
                stamp -= offset
            elif timing:
                # Unknown DOT offset: preserve the remote-to-remote comparison.
                stamp = None
        start = receipt(self.s, ctx, now, self.window, offset)
        if start is not None:
            if stamp is not None and stamp >= start:
                return False
            if stamp is None and row["stamp"] >= ctx["created_at"]:
                return False
            released = self.s.db.execute(
                "SELECT released_to FROM native_push_hold WHERE out_id=?", (row["id"],)
            ).fetchone()
            if released and released[0] is not None:
                return False
        return True

    def hold(self, rows, route):
        db = self.s.db
        for row in rows:
            db.execute(
                "UPDATE native_out SET state='waiting_context' WHERE id=?", (row["id"],)
            )
            db.execute(
                """INSERT OR REPLACE INTO native_push_hold(out_id,context_id) VALUES(?,?)""",
                (row["id"], route),
            )

    def held_count(self, route):
        return self.s.db.execute(
            """SELECT count(DISTINCT source) FROM native_push_hold h JOIN native_out o
               ON o.id=h.out_id WHERE h.context_id=? AND o.state='waiting_context'""",
            (route,),
        ).fetchone()[0]

    def prepare(self, row, ctx, now):
        """Return sendable rows, or an empty list after deferring / creating a reminder."""
        s, db = self.s, self.s.db
        if not self.is_push(row, ctx, now):
            return [row]
        route = ctx["context_id"]
        summary = s.get("push_summary") or [None]
        remaining = remaining_budget(s, self.budget, now)
        if remaining == 0 or s.get("push_limited_route") == route:
            self.hold([row], route)
            return []
        if row["id"] == summary[0]:
            count = self.held_count(route)
            if not count:
                db.execute(
                    "UPDATE native_out SET state='expired',body='null' WHERE id=?",
                    (row["id"],),
                )
                return []
            if json.loads(row["body"]) != reminder(count):
                db.execute(
                    "UPDATE native_out SET body=? WHERE id=?",
                    (json.dumps(reminder(count)), row["id"]),
                )
                return []
            return [row]
        if remaining == 1:
            held = [
                r
                for r in db.execute(
                    "SELECT * FROM native_out WHERE state='queued' AND priority>=?",
                    (row["priority"],),
                )
                if r["id"] != summary[0] and self.is_push(r, ctx, now)
            ]
            self.hold(held, route)
            count = self.held_count(route)
            existing = db.execute(
                "SELECT state FROM native_out WHERE id=?", (summary[0],)
            ).fetchone()
            if existing and existing[0] == "queued":
                db.execute(
                    "UPDATE native_out SET body=? WHERE id=?",
                    (json.dumps(reminder(count)), summary[0]),
                )
                return []
            source = "push-summary:" + uuid.uuid4().hex
            mid = s.enqueue(source, 0, now, "text", reminder(count), row["priority"])
            s.put("push_summary", [mid, route])
            return []
        if row["priority"] != 1 or row["kind"] != "text" or row["part"] != 0:
            return [row]
        # Only merge complete, single-text replies. Never reorder a multipart reply.
        ready = db.execute(
            """SELECT at FROM native_push_ready WHERE out_id=?
            AND NOT EXISTS(SELECT 1 FROM native_out WHERE source=? AND part>0)""",
            (row["id"], row["source"]),
        ).fetchone()
        if not ready:
            return [row]
        # Opt-in, leading edge for an isolated live text only. A finite
        # budget, a retry, a burst or a backlog keeps the regular merge path.
        if (self.instant_first and self.budget is None and row["attempts"] == 0
                and not row["retry"] and 0 <= now - ready[0] < 1
                and db.execute(
                    """SELECT 1 FROM native_latency WHERE source=?
                       AND coalesce(updated,created)-clock_offset BETWEEN ? AND ?""",
                    (row["source"], now - 15, now + 1),
                ).fetchone()
                and not db.execute("SELECT 1 FROM native_push_log WHERE at>? LIMIT 1", (now - 5,)).fetchone()
                and not db.execute(
                    """SELECT 1 FROM native_out WHERE id!=? AND priority=1
                       AND state IN ('queued','waiting_context','sending') LIMIT 1""",
                    (row["id"],),
                ).fetchone()):
            return [row]
        deadline = ready[0] + 3
        if now < deadline:
            db.execute(
                "UPDATE native_out SET retry=? WHERE id=?", (deadline, row["id"])
            )
            return []
        group = [row]
        text = json.loads(row["body"])
        for other in db.execute(
            """SELECT o.*,r.at AS ready_at FROM native_out o
              JOIN native_push_ready r ON r.out_id=o.id WHERE o.id!=? AND o.state='queued'
              AND o.priority=1 ORDER BY o.stamp,o.source,o.part""",
            (row["id"],),
        ):
            if (
                other["ready_at"] < ready[0]
                or other["ready_at"] > deadline
                or other["kind"] != "text"
                or other["part"]
                or other["retry"] > now
                or not self.is_push(other, ctx, now)
                or db.execute(
                    "SELECT 1 FROM native_out WHERE source=? AND part>0",
                    (other["source"],),
                ).fetchone()
            ):
                break
            candidate = text + "\n\n" + json.loads(other["body"])
            if (
                len(candidate) > MAX_TEXT_CHARS
                or len(candidate.encode()) > MAX_TEXT_BYTES
            ):
                break
            group.append(other)
            text = candidate
        return group

    def reserve(self, group, now):
        """Reserve before the network write. Unknown outcomes retain one unit across restart."""
        db, leader = self.s.db, group[0]["id"]
        db.execute("DELETE FROM native_push_log WHERE at<=?", (now - 86400,))
        db.execute("INSERT INTO native_push_log VALUES(?,?)", (leader, now))
        for row in group[1:]:
            db.execute(
                "INSERT INTO native_push_member VALUES(?,?)", (row["id"], leader)
            )
            db.execute(
                "UPDATE native_out SET state='sending',attempts=attempts+1 WHERE id=?",
                (row["id"],),
            )

    def settle(self, group, ctx, error, state):
        if state not in ("uncertain", "accepted"):
            self.s.db.execute(
                "DELETE FROM native_push_log WHERE out_id=?", (group[0]["id"],)
            )
        if error == "possible_context_expired" and state == "waiting_context":
            route = ctx["context_id"]
            self.s.put("push_limited_route", route)
            self.hold(group, route)


def reminder(count):
    return f"DOT 有 {count} 条新消息，回复任意内容即可收到。"


def refresh_notifications(store):
    """A held notification remains subject to the original permission, expiry and quiet hours."""
    ctx = store._notification_context(store._binding())
    if ctx:
        store.db.execute(
            """UPDATE notifications SET status='queued' WHERE status='context_required'
            AND id IN (SELECT id FROM native_push_notice_hold WHERE route!=?)
            AND error IN ('fresh_context_required','possible_context_expired','operation_failed')""",
            (ctx["context_id"],),
        )
        summary = store.get("push_notice_summary")
        if summary and summary[1] != ctx["context_id"]:
            store.db.execute(
                """UPDATE notifications SET status='expired',text='' WHERE id=?
                AND status IN ('queued','context_required')""",
                (summary[0],),
            )
            store.put("push_notice_summary", None)


def reserve_notification(store, claim):
    db, now = store.db, store.clock()
    ctx = store._notification_context(store._binding())
    mid = claim["notification_id"]
    row = db.execute("SELECT * FROM notifications WHERE id=?", (mid,)).fetchone()
    if ctx["context_id"] != row["context_id"]:
        db.execute(
            "UPDATE notifications SET status='queued',attempts=attempts-1 WHERE id=?",
            (mid,),
        )
        return False
    held = db.execute(
        "SELECT route FROM native_push_notice_hold WHERE id=?", (mid,)
    ).fetchone()
    route = ctx["context_id"]
    summary = store.get("push_notice_summary") or [None]
    start = receipt(store, ctx, now, store.get("reply_window_seconds", 600))
    push = (
        summary[0] == mid
        or start is None
        or (row["created_at"] < start and not (held and held[0] != route))
    )
    remaining = remaining_budget(store, store.get("push_budget"), now)
    if push and (
        store.get("push_limited_route") == route
        or remaining == 0
        or (remaining == 1 and mid != summary[0])
    ):
        db.execute(
            """UPDATE notifications SET status='context_required',attempts=attempts-1,
            error='fresh_context_required' WHERE id=?""",
            (mid,),
        )
        db.execute(
            "INSERT OR REPLACE INTO native_push_notice_hold VALUES(?,?)", (mid, route)
        )
        if (
            remaining == 1
            and store.get("push_limited_route") != route
            and mid != summary[0]
        ):
            count = db.execute(
                """SELECT count(*) FROM notifications WHERE expires_at>? AND
                status IN ('queued','context_required') AND id IS NOT ?""",
                (now, summary[0]),
            ).fetchone()[0]
            old = db.execute(
                "SELECT status FROM notifications WHERE id=?", (summary[0],)
            ).fetchone()
            if old and old[0] == "queued":
                db.execute(
                    "UPDATE notifications SET text=? WHERE id=?",
                    (reminder(count), summary[0]),
                )
            else:
                # Keep the reminder inside the permission-controlled notification queue.
                msg = "push_notice_" + uuid.uuid4().hex
                db.execute(
                    """INSERT INTO notifications(id,account,peer,digest,text,created_at,expires_at,status)
                    VALUES(?,?,?,?,?,?,?,'queued')""",
                    (
                        msg,
                        row["account"],
                        row["peer"],
                        msg,
                        reminder(count),
                        now,
                        row["expires_at"],
                    ),
                )
                store.put("push_notice_summary", [msg, route])
        return False
    db.execute(
        """INSERT INTO native_out(id,source,part,stamp,kind,body,state,priority)
        VALUES(?,?,0,?,'notification','null','sending',0) ON CONFLICT(id) DO UPDATE SET state='sending'""",
        (mid, mid, now),
    )
    db.execute(
        "INSERT OR REPLACE INTO native_delivery(out_id,client_id,sent_at) VALUES(?,?,?)",
        (mid, mid, now),
    )
    if push:
        db.execute("DELETE FROM native_push_log WHERE at<=?", (now - 86400,))
        db.execute("INSERT INTO native_push_log VALUES(?,?)", (mid, now))
    return True
