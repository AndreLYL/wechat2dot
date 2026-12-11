"""Native send receipts and bounded echo reconciliation, scoped to the pinned binding."""

import json

from wechat_dot_bridge.message_format import reference_id

ECHO_WINDOW = 120

SCHEMA = """
CREATE TABLE IF NOT EXISTS native_delivery(
    out_id TEXT PRIMARY KEY REFERENCES native_out(id), client_id TEXT UNIQUE NOT NULL,
    message_id TEXT, sent_at REAL NOT NULL, echo_at REAL, reported INTEGER DEFAULT 0,
    response_at REAL, rtt REAL);
CREATE INDEX IF NOT EXISTS native_delivery_message ON native_delivery(message_id);
CREATE INDEX IF NOT EXISTS native_delivery_pending ON native_delivery(sent_at)
    WHERE echo_at IS NULL AND reported=0;
CREATE TABLE IF NOT EXISTS native_pending_echo(message_id TEXT PRIMARY KEY, at REAL NOT NULL);
CREATE TRIGGER IF NOT EXISTS native_receipt_after_echo AFTER UPDATE OF message_id ON native_delivery
WHEN NEW.echo_at IS NULL AND EXISTS (
    SELECT 1 FROM native_pending_echo WHERE message_id=NEW.message_id AND at BETWEEN NEW.sent_at AND NEW.sent_at+120)
BEGIN
    UPDATE native_delivery SET echo_at=(SELECT at FROM native_pending_echo WHERE message_id=NEW.message_id)
        WHERE out_id=NEW.out_id;
    INSERT INTO native_log(at,code,ref) SELECT at,'delivery_echo',NEW.out_id FROM native_pending_echo
        WHERE message_id=NEW.message_id;
    DELETE FROM native_pending_echo WHERE message_id=NEW.message_id;
END;
CREATE TABLE IF NOT EXISTS native_latency(
    source TEXT PRIMARY KEY, created REAL, updated REAL, clock_offset REAL, first_seen REAL, done_seen REAL,
    frozen REAL, first_accepted REAL, last_accepted REAL, parts INTEGER DEFAULT 0);
CREATE TRIGGER IF NOT EXISTS native_latency_part AFTER INSERT ON native_out BEGIN
    UPDATE native_latency SET parts=parts+1,last_accepted=NULL WHERE source=new.source;
END;
"""


def accepted(store, row, when):
    """Called in the same transaction as the authoritative state transition."""
    rows = store.db.execute(
        """SELECT o.source,o.kind FROM native_push_member g JOIN native_out o ON o.id=g.member
           WHERE g.leader=?""",
        (row["id"],),
    )
    for part in [row, *rows]:
        _mark_source(store, part, when)


def _mark_source(store, row, when):
    source = row["source"]
    store.db.execute(
        """UPDATE native_latency SET first_accepted=coalesce(first_accepted,?),
           last_accepted=CASE WHEN NOT EXISTS
               (SELECT 1 FROM native_out WHERE source=? AND state!='accepted')
               THEN ? ELSE NULL END WHERE source=?""",
        (when, source, when, source),
    )
    if row["kind"] == "text":
        store.db.execute(
            """UPDATE native_text SET accepted_at=? WHERE source=? AND NOT EXISTS
               (SELECT 1 FROM native_out WHERE source=? AND kind='text' AND state!='accepted')""",
            (when, source, source),
        )


def echoes(store, binding, messages):
    messages = [
        m
        for m in messages
        if isinstance(m, dict)
        and type(m.get("message_type")) is int
        and m["message_type"] == 2
        and not (m.get("room_id") or m.get("group_id") or m.get("delete_time_ms"))
    ]
    if not messages:
        return
    with store._transaction():
        owner = store._binding()
        if owner["id"] != binding["id"] or owner["owner"] != binding["owner"]:
            return
        now = store.clock()
        account = owner["id"]
        senders = [None, "", account]
        if account.endswith("-im-bot"):
            senders.append(account[:-7] + "@im.bot")
        elif account.endswith("@im.bot"):
            senders.append(account[:-7] + "-im-bot")
        for msg in messages:
            if (
                msg.get("from_user_id") not in senders
                or msg.get("message_state", 2) != 2
            ):
                continue
            if msg.get("to_user_id") not in (None, "", owner["owner"]):
                continue
            client, server = (
                reference_id(msg.get("client_id")),
                reference_id(msg.get("message_id")),
            )
            category = (
                "both"
                if client and server
                else "client"
                if client
                else "message"
                if server
                else "none"
            )
            store.event("probe_echo_" + category)
            if not (client or server):
                continue
            rows = store.db.execute(
                """SELECT d.client_id,d.message_id,o.* FROM native_delivery d JOIN native_out o ON o.id=d.out_id
                   WHERE (d.client_id=? OR d.message_id=?) AND d.echo_at IS NULL
                   AND d.sent_at BETWEEN ? AND ? AND o.state IN ('sending','accepted','uncertain') LIMIT 2""",
                (client, server, now - ECHO_WINDOW, now),
            ).fetchall()
            if not rows and server and not client:
                # getupdates can finish before sendmessage returns its server ID.
                # Keep only the ID and time while a matching operation is outstanding.
                store.db.execute(
                    """INSERT OR IGNORE INTO native_pending_echo SELECT ?,? WHERE EXISTS
                       (SELECT 1 FROM native_delivery d JOIN native_out o ON o.id=d.out_id
                        WHERE o.state='sending' AND d.message_id IS NULL AND d.sent_at BETWEEN ? AND ?)""",
                    (server, now, now - ECHO_WINDOW, now),
                )
            if len(rows) != 1:
                continue
            row = rows[0]
            if (client and client != row["client_id"]) or (
                row["message_id"] and server and server != row["message_id"]
            ):
                continue
            store.db.execute(
                "UPDATE native_delivery SET echo_at=?,message_id=coalesce(message_id,?) WHERE out_id=?",
                (now, server, row["id"]),
            )
            if row["state"] != "accepted":
                if (
                    server
                    and row["kind"] == "text"
                    and row["priority"] == 1
                    and not store.db.execute(
                        "SELECT 1 FROM native_push_member WHERE leader=? LIMIT 1",
                        (row["id"],),
                    ).fetchone()
                ):
                    store.remember_sent_reference(
                        binding,
                        row["source"],
                        {"message_id": server},
                        {"text": json.loads(row["body"])},
                    )
                store.db.execute(
                    "UPDATE native_out SET state='accepted',body='null' WHERE id=?",
                    (row["id"],),
                )
                accepted(store, row, now)
            store.event("delivery_echo", row["id"])


def expire(store):
    with store._transaction():
        store.db.execute(
            "DELETE FROM native_pending_echo WHERE at<?", (store.clock() - ECHO_WINDOW,)
        )
        rows = store.db.execute(
            """SELECT out_id FROM native_delivery WHERE echo_at IS NULL AND reported=0 AND sent_at<?""",
            (store.clock() - ECHO_WINDOW,),
        ).fetchall()
        for (out_id,) in rows:
            store.event("no_echo", out_id)
            store.db.execute(
                "UPDATE native_delivery SET reported=1 WHERE out_id=?", (out_id,)
            )
