#!/usr/bin/env python3
"""Read the native service's P1–P6 observations. Only --send enqueues a fixed test message."""

import argparse
from contextlib import closing
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import time
from uuid import uuid4
from types import SimpleNamespace

import platformdirs

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from wechat2dot.platform import check_private_path
from wechat2dot.sync.latency import percentiles
from wechat2dot.sync.route_clock import receipt
from wechat2dot.sync.probes import PROBE_SOURCE, PROBE_TTL
from wechat2dot.sync.store import digest

_REQUIRED = {
    "native_meta",
    "native_latency",
    "native_out",
    "native_delivery",
    "native_push_log",
}
_FIELDS = {"source", "room_id", "source.account_user_id", "timestamp", "typing"}
_COUNTERS = {
    "probe_echo_both",
    "probe_echo_client",
    "probe_echo_message",
    "probe_echo_none",
    "typing_on_ok",
    "typing_off_ok",
    "typing_failed",
    "typing_rate_limited",
    "typing_breaker_open",
    "probe_stream_seen",
    "probe_body_growth",
    "probe_stream_growth",
}
_BUSY = "('queued','sending','waiting_context')"


class Unavailable(Exception):
    """Only these locally defined numeric return codes can reach diagnostic output."""

    def __init__(self, code):
        self.code = code


def _meta(db, key, default=None):
    result = db.execute("SELECT v FROM native_meta WHERE k=?", (key,)).fetchone()
    return json.loads(result[0]) if result else default


def _number(value):
    return value if type(value) in (float, int) and math.isfinite(value) else None


def _open(root, send):
    state = check_private_path(root / "state", directory=True)
    path = check_private_path(state / "bridge.sqlite3")
    mode = "rw" if send else "ro"
    db = sqlite3.connect(
        path.as_uri() + "?mode=" + mode, uri=True, timeout=1, isolation_level=None
    )
    try:
        tables = {
            r[0]
            for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if not _REQUIRED.issubset(tables):
            raise Unavailable(2)
        if not send:
            db.execute("PRAGMA query_only=ON")
        return db
    except BaseException:
        db.close()
        raise


def observe(db, now):
    """Counters are local observations, never evidence of rendering on a device."""
    since = now - 86400
    counts = dict(
        db.execute(
            "SELECT code,count(*) FROM native_log WHERE at>=? AND code IN ("
            + ",".join("?" for _ in _COUNTERS)
            + ") GROUP BY code",
            (since, *_COUNTERS),
        )
    )

    def count(name):
        return counts.get(name, 0)

    sent, echoed, expired = db.execute(
        """SELECT count(*),count(echo_at),count(CASE WHEN reported=1 THEN 1 END)
           FROM native_delivery WHERE sent_at>=?""",
        (since,),
    ).fetchone()
    p1 = dict(
        sent=sent,
        matched=echoed,
        no_echo=expired,
        both_ids=count("probe_echo_both"),
        client_id_only=count("probe_echo_client"),
        message_id_only=count("probe_echo_message"),
        neither=count("probe_echo_none"),
    )
    session = _meta(db, "probe_session", {})
    accepted, uncertain = db.execute(
        """SELECT count(CASE WHEN o.state='accepted' THEN 1 END),
                  count(CASE WHEN o.state='uncertain' THEN 1 END)
           FROM native_delivery d JOIN native_out o ON d.out_id=o.id WHERE d.sent_at>=?""",
        (session.get("start", since),),
    ).fetchone()
    received = db.execute(
        "SELECT count(*) FROM messages WHERE rowid>?", (session.get("inbound_row", 0),)
    ).fetchone()[0]
    heartbeat = _meta(db, "probe_heartbeat", {})
    offsets = _number(_meta(db, "dot_clock_offset"))
    age = _number(_meta(db, "probe_runtime_tick"))
    return dict(
        runtime_age_seconds=round(now - age, 3) if age else None,
        P1=p1,
        P2=dict(
            accepted=accepted,
            uncertain=uncertain,
            inbound=received,
            default_channel=int(session.get("channel") == "default"),
            legacy_channel=int(session.get("channel") == "legacy"),
            custom_channel=int(session.get("channel") == "custom"),
            send_rtt_seconds=percentiles(
                r[0]
                for r in db.execute(
                    "SELECT rtt FROM native_delivery WHERE sent_at>=? AND response_at IS NOT NULL",
                    (session.get("start", since),),
                )
            ),
        ),
        P3={k: count(k) for k in sorted(_COUNTERS) if k.startswith("typing_")},
        P4=dict(
            streaming_seen=count("probe_stream_seen"),
            growing_prefix=count("probe_body_growth"),
            growing_while_streaming=count("probe_stream_growth"),
        ),
        P5=dict(
            count=_number(heartbeat.get("count", 0)),
            fields=sorted(_FIELDS.intersection(heartbeat.get("fields", []))),
            interval_seconds=_number(heartbeat.get("interval_seconds")),
        ),
        P6=dict(
            updated_minus_created_seconds=percentiles(
                r[0]
                for r in db.execute(
                    "SELECT updated-created FROM native_latency WHERE first_seen>=?",
                    (since,),
                )
            ),
            date_samples=_number(_meta(db, "dot_clock_samples", 0)),
            clock_offset_seconds=offsets,
        ),
    )


def enqueue(db, now):
    """Place exactly one expiring ordinary text probe behind the running single consumer."""
    db.execute("BEGIN IMMEDIATE")
    try:
        heartbeat = _meta(db, "probe_runtime_tick", 0)
        if not 0 <= now - heartbeat < 15:
            raise Unavailable(3)
        if (
            any(
                _meta(db, key)
                for key in (
                    "paused",
                    "closed_context",
                    "protocol_stop",
                    "dot_error",
                    "wx_error",
                )
            )
            or _meta(db, "wx_retry", 0) > now
        ):
            raise Unavailable(4)
        row = db.execute(
            """SELECT r.created_at,r.context_id FROM notification_routes r JOIN binding b
                            ON r.account=b.id AND r.peer=b.owner WHERE b.enabled=1 AND b.status='ready'
                            AND b.send_retry_at<=? AND r.context_token!=''""",
            (now,),
        ).fetchall()
        if len(row) != 1:
            raise Unavailable(4)
        window = _meta(db, "reply_window_seconds", 600) - PROBE_TTL
        route = dict(created_at=row[0][0], context_id=row[0][1])
        store = SimpleNamespace(db=db, get=lambda key: _meta(db, key))
        if receipt(store, route, now, math.nextafter(window, -math.inf)) is None:
            raise Unavailable(4)
        if (
            db.execute(
                "SELECT 1 FROM native_out WHERE state IN " + _BUSY + " LIMIT 1"
            ).fetchone()
            or db.execute(
                "SELECT 1 FROM native_seen WHERE state IN ('observing','streaming') LIMIT 1"
            ).fetchone()
            or db.execute(
                "SELECT 1 FROM notifications WHERE status IN ('queued','sending','context_required') LIMIT 1"
            ).fetchone()
        ):
            raise Unavailable(5)
        source = PROBE_SOURCE + uuid4().hex
        mid = "n_" + digest(source + ":0")
        db.execute(
            """INSERT INTO native_out(id,source,part,stamp,kind,body,priority)
                      VALUES(?,?,0,?,'text',?,1)""",
            (
                mid,
                source,
                now,
                json.dumps("微信互动探针：**加粗**、`代码`。", ensure_ascii=False),
            ),
        )
        db.commit()
        return mid
    except BaseException:
        db.rollback()
        raise


def send(db, wait):
    mid = enqueue(db, time.time())
    start = time.monotonic()
    try:
        while True:
            state, echoes = db.execute(
                """SELECT o.state, d.echo_at FROM native_out o LEFT JOIN native_delivery d ON o.id=d.out_id
                   WHERE o.id=?""",
                (mid,),
            ).fetchone()
            left = wait - (time.monotonic() - start)
            if echoes or state in {"failed", "expired", "archived"} or left <= 0:
                break
            time.sleep(min(0.25, left))
    finally:
        # An in-flight operation retains its original outcome. A pending marker
        # also has a sender-side deadline if the probe process itself is killed.
        db.execute(
            """UPDATE native_out SET state='expired',body='null'
                      WHERE id=? AND state IN ('queued','waiting_context')""",
            (mid,),
        )
    state, echoed, receipt = db.execute(
        """SELECT o.state,d.echo_at,EXISTS(SELECT 1 FROM native_log WHERE code='probe_http_receipt' AND ref=o.id)
           FROM native_out o LEFT JOIN native_delivery d ON o.id=d.out_id WHERE o.id=?""",
        (mid,),
    ).fetchone()
    return dict(
        accepted=int(state == "accepted"),
        uncertain=int(state == "uncertain"),
        http_receipt=receipt,
        in_flight=int(state == "sending"),
        matched=int(echoed is not None),
        elapsed_seconds=round(time.monotonic() - start, 3),
    )


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--home",
        type=Path,
        default=Path(
            os.environ.get("WECHAT2DOT_HOME")
            or platformdirs.user_data_dir("wechat2dot", appauthor=False)
        ),
    )
    p.add_argument(
        "--send",
        action="store_true",
        help="enqueue one fixed message to your bound WeChat",
    )
    p.add_argument(
        "--wait",
        type=float,
        default=125,
        help="seconds to observe the optional send, 1–130",
    )
    args = p.parse_args(argv)
    if not math.isfinite(args.wait) or not 1 <= args.wait <= 130:
        p.error("--wait must be between 1 and 130 seconds")
    try:
        with closing(_open(args.home.absolute(), args.send)) as db:
            result = {"ret": 0}
            if args.send:
                result["send"] = send(db, args.wait)
                if not result["send"]["accepted"]:
                    result["ret"] = 6
            db.execute("BEGIN")
            try:
                result.update(observe(db, time.time()))
            finally:
                db.rollback()
    except (ValueError, TypeError, AttributeError, OverflowError, sqlite3.Error, OSError):
        result = {"ret": 2}
    except Unavailable as exc:
        result = {"ret": exc.code}
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    return result["ret"]


if __name__ == "__main__":
    raise SystemExit(main())
