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
