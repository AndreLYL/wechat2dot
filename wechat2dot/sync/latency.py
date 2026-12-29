"""Phase timings. All local intervals use one clock, and receipt samples exclude echoes."""

import math

from wechat_dot_bridge.message_format import MAX_TEXT_BYTES, MAX_TEXT_CHARS


def measured(store, source, created, updated, now, streaming, offset):
    store.db.execute(
        """INSERT INTO native_latency(source,created,updated,clock_offset,first_seen,done_seen)
           VALUES(?,?,?,?,?,?) ON CONFLICT(source) DO UPDATE SET
           done_seen=CASE WHEN excluded.done_seen IS NULL THEN NULL
                          ELSE coalesce(native_latency.done_seen,excluded.done_seen) END,
           updated=coalesce(excluded.updated,native_latency.updated),
           clock_offset=coalesce(native_latency.clock_offset,excluded.clock_offset)""",
        (
            source,
            created,
            updated if updated is not None and math.isfinite(updated) else None,
            offset,
            now,
            None if streaming else now,
        ),
    )


def debug_parts(store, parts, source, now):
    if not parts or not store.get("debug"):
        return
    timing = store.db.execute(
        "SELECT first_seen,done_seen FROM native_latency WHERE source=?", (source,)
    ).fetchone()
    if not timing or timing["done_seen"] is None:
        return
    footer = f"耗时：首次观察 → 完成 {timing['done_seen'] - timing['first_seen']:.2f} s，完成 → 冻结 {now - timing['done_seen']:.2f} s"
    if parts[-1][0] == "text":
        text = parts[-1][1] + "\n" + footer
        if len(text) <= MAX_TEXT_CHARS and len(text.encode()) <= MAX_TEXT_BYTES:
            parts[-1] = ("text", text)
            return
    parts.append(("text", footer))


def percentiles(samples):
    data = sorted(v for v in samples if v is not None and math.isfinite(v) and v >= 0)
    if not data:
        return {"n": 0, "p50": None, "p95": None}

    def percentile(p):
        pos = p * (len(data) - 1)
        lo, hi = math.floor(pos), math.ceil(pos)
        return round(data[lo] + (pos - lo) * (data[hi] - data[lo]), 4)

    return {"n": len(data), "p50": percentile(0.5), "p95": percentile(0.95)}


STAGES = {
    "created_to_seen": ("创建 → 首次观察", "first_seen-created+clock_offset"),
    "seen_to_done": ("首次观察 → 完成", "done_seen-first_seen"),
    "done_to_frozen": ("完成 → 冻结", "frozen-done_seen"),
    "frozen_to_first_accepted": ("冻结 → 首段受理", "first_accepted-frozen"),
    "done_to_first_accepted": ("完成 → 首段受理", "first_accepted-done_seen"),
    "first_to_last_accepted": ("首段 → 全部受理", "last_accepted-first_accepted"),
}


def first_receipt_summary(db):
    data = percentiles(
        row[0]
        for row in db.execute(
            "SELECT first_accepted-done_seen FROM native_latency WHERE first_accepted IS NOT NULL"
        )
    )
    if not data["n"]:
        return "完成 → 首段受理：暂无样本。"
    return f"完成 → 首段受理：p50 {data['p50']:.2f} s，p95 {data['p95']:.2f} s（{data['n']} 条）。"


def report(db):
    result = {
        key: percentiles(r[0] for r in db.execute(f"SELECT {expr} FROM native_latency"))
        for key, (_, expr) in STAGES.items()
    }
    result["text_send_rtt"] = percentiles(
        r[0]
        for r in db.execute(
            "SELECT rtt FROM native_delivery WHERE response_at IS NOT NULL"
        )
    )
    return result


def describe(data):
    labels = {k: label for k, (label, _) in STAGES.items()}
    labels["text_send_rtt"] = "文字发送接口 RTT"
    lines = []
    for key, label in labels.items():
        row = data.get(key)
        lines.append(
            f"{label}：p50 {row['p50']:.3f} s，p95 {row['p95']:.3f} s（{row['n']}）"
            if row and row["n"]
            else f"{label}：暂无样本"
        )
    return "\n".join(lines)


# Separate extension tables keep old readers and positional INSERTs compatible.
SCHEMA = """
CREATE TABLE IF NOT EXISTS native_post_clock(
    mid TEXT PRIMARY KEY REFERENCES native_in(mid) ON DELETE CASCADE,
    started REAL NOT NULL, finished REAL, elapsed REAL, result TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS native_answer_clock(
    source TEXT PRIMARY KEY REFERENCES native_seen(id) ON DELETE CASCADE,
    mid TEXT REFERENCES native_in(mid) ON DELETE SET NULL, signal_at REAL
);
CREATE TABLE IF NOT EXISTS native_send_clock(
    out_id TEXT PRIMARY KEY REFERENCES native_out(id) ON DELETE CASCADE,
    class TEXT NOT NULL, claimed REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS native_post_ref ON native_in_refs(dot_mid);
"""


def post_start(store, mid):
    store.db.execute(
        """INSERT INTO native_post_clock(mid,started,result) VALUES(?,?,'sending')
           ON CONFLICT(mid) DO UPDATE SET started=excluded.started,finished=NULL,
           elapsed=NULL,result='sending'""",
        (mid, store.clock()),
    )


def post_end(store, mid, elapsed, result):
    store.db.execute(
        "UPDATE native_post_clock SET finished=?,elapsed=?,result=? WHERE mid=?",
        (store.clock(), elapsed, result, mid),
    )


def relation(store, source, item):
    # DOT does not always provide reply_to. Never pair by adjacency or a shared room.
    reply = item.get("reply_to")
    target = reply.get("message_id") if isinstance(reply, dict) else None
    link = None
    if isinstance(target, str) and 0 < len(target) <= 256:
        matches = store.db.execute(
            """SELECT r.mid FROM native_in_refs r JOIN native_in i ON i.mid=r.mid
               WHERE r.dot_mid=? AND i.state='accepted' LIMIT 2""",
            (target,),
        ).fetchall()
        if len(matches) == 1:
            link = matches[0][0]
    signal_at = getattr(store, "room_signals", {}).pop(source, None)
    if link is not None or signal_at is not None:
        store.db.execute(
            """INSERT INTO native_answer_clock(source,mid,signal_at) VALUES(?,?,?)
               ON CONFLICT(source) DO UPDATE SET mid=coalesce(excluded.mid,native_answer_clock.mid),
               signal_at=coalesce(native_answer_clock.signal_at,excluded.signal_at)""",
            (source, link, signal_at),
        )


def claimed(store, group, push, claim_at):
    for row in group:
        category = (
            "push"
            if push
            else "command"
            if row["source"].startswith("command:")
            else "reply_window"
            if row["priority"] == 1
            else "service"
        )
        store.db.execute(
            """INSERT OR REPLACE INTO native_send_clock(out_id,class,claimed)
               VALUES(?,?,?)""",
            (row["id"], category, claim_at),
        )


def recent(db, limit=30):
    """Bounded owner diagnostic. Never include message contents, IDs, URLs or exact times."""
    if type(limit) is not int or not 1 <= limit <= 200:
        raise ValueError("invalid_limit")

    def diff(start, end):
        if start is None or end is None or end < start:
            return None
        return round(end - start, 4)

    inbound = []
    for r in db.execute(
        """SELECT t.at, i.state, i.attempts, p.started,p.finished,p.elapsed,p.result,
                  c.response_at, c.echo_at, o.state,
                  EXISTS(SELECT 1 FROM attachments a WHERE a.message_id=i.mid)
                  OR EXISTS(SELECT 1 FROM attachment_links a WHERE a.message_id=i.mid)
           FROM native_in i JOIN message_timeline t ON t.message_id=i.mid AND t.stage='received'
           LEFT JOIN native_post_clock p ON p.mid=i.mid
           LEFT JOIN native_out o ON o.source='command:'||i.mid AND o.part=0
           LEFT JOIN native_delivery c ON c.out_id=o.id
           ORDER BY t.id DESC LIMIT ?""",
        (limit,),
    ):
        (
            rec,
            state,
            attempts,
            started,
            done,
            elapsed,
            result,
            http,
            echo,
            outcome,
            media,
        ) = r
        inbound.append(
            dict(
                path="command" if outcome else "media" if media else "text",
                state=state,
                attempts=attempts,
                received_to_last_post=diff(rec, started),
                post_elapsed=round(elapsed, 4) if elapsed is not None else None,
                received_to_last_post_result=diff(rec, done),
                post_result=result,
                command_received_to_http=diff(rec, http)
                if outcome == "accepted"
                else None,
            )
        )
    outbound = []
    for r in db.execute(
        """SELECT l.first_seen,l.done_seen,l.frozen,l.first_accepted,l.last_accepted,
                  l.parts,q.at,c.class,d.sent_at,d.rtt,o.state,o.attempts,o.kind,
                  a.signal_at,t.at,g.leader IS NOT NULL,h.out_id IS NOT NULL
           FROM native_latency l
           LEFT JOIN native_out o ON o.source=l.source AND o.part=0
           LEFT JOIN native_send_clock c ON c.out_id=o.id
           LEFT JOIN native_push_ready q ON q.out_id=o.id
           LEFT JOIN native_push_member g ON g.member=o.id
           LEFT JOIN native_push_hold h ON h.out_id=o.id
           LEFT JOIN native_delivery d ON d.out_id=coalesce(g.leader,o.id)
           LEFT JOIN native_answer_clock a ON a.source=l.source
           LEFT JOIN message_timeline t ON t.message_id=a.mid AND t.stage='received'
           ORDER BY l.first_seen DESC,l.rowid DESC LIMIT ?""",
        (limit,),
    ):
        (
            seen,
            done,
            frozen,
            first,
            last,
            parts,
            ready,
            category,
            sent,
            rtt,
            state,
            attempts,
            kind,
            signal,
            received,
            merged,
            held,
        ) = r
        outbound.append(
            dict(
                path=category or "unknown",
                kind=kind,
                state=state,
                attempts=attempts,
                parts=parts,
                merged=bool(merged),
                held=bool(held),
                signal_to_seen=diff(signal, seen),
                seen_to_done=diff(seen, done),
                done_to_frozen=diff(done, frozen),
                ready_to_send=diff(ready, sent),
                send_rtt=round(rtt, 4) if rtt is not None else None,
                done_to_first_accept=diff(done, first),
                first_to_last_accept=diff(first, last),
                linked_received_to_first_accept=diff(received, first),
            )
        )
    groups = {}
    for label in ("reply_window", "push", "unknown"):
        sample = [r for r in outbound if r["path"] == label]
        groups[label] = dict(
            n=len(sample),
            missing_accept=sum(r["done_to_first_accept"] is None for r in sample),
            retried=sum((r["attempts"] or 0) > 1 for r in sample),
            ready_to_send=percentiles(r["ready_to_send"] for r in sample),
            done_to_first_accept=percentiles(r["done_to_first_accept"] for r in sample),
            linked_received_to_first_accept=percentiles(
                r["linked_received_to_first_accept"] for r in sample
            ),
        )
    return dict(
        units="seconds",
        order="newest_first",
        inbound=inbound,
        outbound=outbound,
        groups=groups,
        note="按收发方向独立排序。回复窗口表示路由分类。仅用明确的 DOT 回复关系关联问答。缺失或时钟逆序为 null。微信受理不代表手机可见。",
    )
