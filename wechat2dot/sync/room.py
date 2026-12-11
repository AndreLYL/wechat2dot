"""Read-only room reconciliation. Socket events are wakeups, never the source of content."""

import asyncio
import math
import re

from wechat_dot_bridge.message_format import split_text
from wechat2dot.dot.client import (
    PAGE_LIMIT,
    DotProtocolError,
    attachments_of,
    in_progress,
    message_text,
    oldest_first,
    sender_of,
    timestamp_of,
)
from . import latency
from .cards import approval_view, linked_tasks
from .layout_blocks import layout_blocks
from .layout_split import split_layout
from .formatted_reply import display_math, filter_blocks
from .probes import GrowthSamples
from .store import CONTENT_STABILITY_SECONDS, digest, packed


_CODEX_THREAD = r"codex://threads/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_THREAD_DESTINATION = rf"(?:https?://)?{_CODEX_THREAD}"
_THREAD_URL = re.compile(rf"(?:https?://)?(?P<uri>{_CODEX_THREAD})", re.IGNORECASE)
_ANGLE_WEB_URL = r"https?://[^\s<>]+"
_MARKDOWN_WEB_URL = r"https?://(?:[^\s()<>\\]|\\[^\r\n]|\([^\s()]*\))+"
_URL_GROUP = r"\([^\s<>`\"()]*\)|\[[^\s<>`\"\[\]]+\]"
_BARE_WEB_URL = (
    rf"https?://(?:[^\s<>`\"()\[\]，。！？；、]|{_URL_GROUP})*"
    rf"(?:[^\s<>`\"()\[\]，。！？；、.,!?;:]|{_URL_GROUP})"
)
_LINK = (
    r"(?<!!)\[(?P<label>(?:[^\[\]\\\r\n]|\\[^\r\n]|\[[^\[\]\r\n]*\])*+)\]\("
    rf"(?P<destination><(?:{_THREAD_DESTINATION}|{_ANGLE_WEB_URL})>"
    rf"|{_THREAD_DESTINATION}|{_MARKDOWN_WEB_URL})"
    r"""(?:[ \t]+(?:"[^"\r\n]*"|'[^'\r\n]*'|\([^)\r\n]*\)))?\)"""
    rf"|<(?P<autolink>{_THREAD_DESTINATION}|{_ANGLE_WEB_URL})>"
    rf"|(?P<bare_codex>(?<![A-Za-z0-9_./:=?&#%+-]){_THREAD_DESTINATION}"
    r"(?![A-Za-z0-9_/?&#%=-]))"
    rf"|{_BARE_WEB_URL}"
)

_MARKUP = re.compile(
    r"^ {0,3}(?P<fence>(?P<fence_char>`|~)(?P=fence_char){2,})[^\r\n]*(?:\r?\n|\Z)"
    r"[\s\S]*?(?:^ {0,3}(?P=fence)(?P=fence_char)*[ \t]*(?:\r?\n|\Z)|\Z)"
    r"|(?<!`)(?P<ticks>`{1,2})(?!`)[^\r\n]*?(?<!`)(?P=ticks)(?!`)"
    rf"|{_LINK}"
    r"|(?P<heading>^#{1,6}[ \t]+)|\*\*(?P<strong>[^*\r\n]+)\*\*",
    re.IGNORECASE | re.MULTILINE,
)
_PROTECTED_LINK = re.compile(rf"`{_CODEX_THREAD}`|{_LINK}", re.IGNORECASE)
_INLINE_CODE = (
    r"(?<![\\`])(?:\\\\)*(?P<code_ticks>`++)[\s\S]*?(?<!`)(?P=code_ticks)(?!`)"
)
_MARKDOWN_LINKS = re.compile(rf"{_INLINE_CODE}|{_LINK}", re.IGNORECASE)


def _render_markup(match):
    if match["heading"]:
        return ""
    if match["strong"]:
        return weixin_text(match["strong"])
    return _render_link(match)


def _render_link(match):
    destination = match["destination"] or match["autolink"] or match["bare_codex"]
    thread = _THREAD_URL.fullmatch(destination.strip("<>")) if destination else None
    if not thread:
        return match.group()
    uri = thread["uri"]
    code = f"`{uri}`"
    label = match["label"]
    label_thread = _THREAD_URL.fullmatch(label.strip()) if label else None
    if label and (not label_thread or label_thread["uri"].lower() != uri.lower()):
        return f"{label}（{code}）"
    return code


def weixin_text(text):
    """Render copyable Codex addresses and preserve ordinary links and code."""
    return _MARKUP.sub(_render_markup, text)


def _render_markdown_links(text):
    return _MARKDOWN_LINKS.sub(_render_link, text)


def _legacy_parts(text):
    rendered = weixin_text(text)
    return split_text(rendered, keep_together=_PROTECTED_LINK) if rendered else []


class RoomReader:
    def __init__(self, store, client, binding, *, inline_images=False):
        self.s, self.client, self.b = store, client, binding
        self.inline_images = inline_images
        self.growth = GrowthSamples()
        self.lock = asyncio.Lock()

    async def read(self, full=False):
        async with self.lock:
            return await self._reconcile(full)

    async def _reconcile(self, full):
        s, b = self.s, self.b
        baseline = s.get("baseline")
        head = s.get("head")
        pending = {
            r[0]
            for r in s.db.execute(
                "SELECT id FROM native_seen WHERE state IN ('streaming','observing')"
            )
        }
        late_pending = {r[0] for r in s.db.execute("SELECT source FROM native_late_files_pending")}
        pending.update(late_pending)
        before = None
        fetched = {}
        link_time = None
        while True:
            page = await self.client.messages(
                b.room_id, PAGE_LIMIT, before=before, account_id=b.account_id
            )
            for item in page:
                ts = timestamp_of(item)
                if (
                    not isinstance(item.get("id"), str)
                    or not item["id"]
                    or ts is None
                    or not math.isfinite(ts)
                ):
                    raise DotProtocolError("unrecognized room message")
                if not isinstance(item.get("content"), dict) or not isinstance(
                    sender_of(item), str
                ):
                    raise DotProtocolError("unrecognized room content")
            if not page:
                break
            oldest = page[0]["id"]
            if oldest in fetched:
                raise DotProtocolError("room pagination did not advance")
            fetched.update((item["id"], item) for item in page)
            if len(page) < PAGE_LIMIT:
                break
            if baseline is None:
                if link_time is None:
                    link_time = timestamp_of(page[-1])
                if timestamp_of(page[0]) < link_time:
                    break
                before = oldest
                continue
            if timestamp_of(page[0]) < baseline["time"] or (
                not full and head in fetched and pending.issubset(fetched)
            ):
                break
            before = oldest
        now = s.clock()
        items = oldest_first(list(fetched.values()))
        with s._transaction():
            if baseline is None:
                # Exclude known ids at the boundary without excluding a new id at the same timestamp.
                boundary = timestamp_of(items[-1]) if items else now
                s.put(
                    "baseline",
                    {
                        "time": boundary,
                        "ids": [i["id"] for i in items if timestamp_of(i) == boundary],
                    },
                )
            else:
                for item in items:
                    stamp = timestamp_of(item)
                    if stamp < baseline["time"] or item["id"] in baseline["ids"]:
                        continue
                    if sender_of(item) in b.human_members and isinstance(
                        item.get("request_id"), str
                    ):
                        s.db.execute(
                            """UPDATE native_in SET state='accepted' WHERE request_id=?
                                     AND state IN ('sending','verify','uncertain')""",
                            (item["request_id"],),
                        )
                        if not item.get("deleted_at"):
                            s.remember_incoming_reference(item["request_id"], item["id"])
                    if sender_of(item) in b.dot_members and not item.get("deleted_at"):
                        mid = item["id"]
                        self.observe(item, stamp, now, late_pending=mid in late_pending)
                        late_pending.discard(mid)
                # Pagination covers the candidate sources, or reaches the room baseline.
                for mid in late_pending:
                    s.clear_late_file_candidate(mid)
            if full and baseline is not None:
                # A full sweep can positively establish that an unfinished item disappeared.
                for pending in s.db.execute(
                    "SELECT id FROM native_seen WHERE state IN ('observing','streaming')"
                ).fetchall():
                    candidate = fetched.get(pending[0])
                    if candidate is None or candidate.get("deleted_at"):
                        s.db.execute(
                            "UPDATE native_seen SET state='removed' WHERE id=?",
                            (pending[0],),
                        )
                        s.event("source_message_removed", pending[0])
                        self.growth.pending.pop(pending[0], None)
            if items:
                s.put("head", items[-1]["id"])
            s.put("dot_ok", now)
        return len(items)

    def observe(self, item, stamp, now, *, late_pending=False):
        s, mid = self.s, item["id"]
        text, files = message_text(item), attachments_of(item)
        source_text = text
        approval = item["content"].get("elicitation")
        prompt = approval_view(approval) if approval else None
        tasks = linked_tasks(item)
        if prompt:
            code = digest(packed([self.b.room_id, mid, approval.get("request_id")]))[
                :16
            ]
            text = (text + "\n" + prompt.describe(code)).strip()
        elif approval:
            text = (text + "\n此请求需在 ChatGPT 中查看和处理。").strip()
        version = digest(packed([text, files, tasks]))
        row = s.db.execute("SELECT * FROM native_seen WHERE id=?", (mid,)).fetchone()
        if row and row["state"] == "frozen":
            if in_progress(item):
                if late_pending:
                    s.clear_late_file_candidate(mid)
                return
            for task in tasks:
                s.db.execute("INSERT OR IGNORE INTO native_cards VALUES(?, 'new')", (task,))
            changed = row["digest"] != version
            if late_pending or (changed and files):
                if s.observe_late_files(mid, stamp, files, now):
                    return
            if changed:
                s.event("changed_after_freeze", mid)
                s.db.execute(
                    "UPDATE native_seen SET digest=? WHERE id=?", (version, mid)
                )
            return
        latency.measured(s, mid, stamp, timestamp_of(item, "updated_at"), now, in_progress(item),
                         getattr(self.client, "clock_offset", None))
        state = "streaming" if in_progress(item) else "observing"
        self.growth.observe(s, mid, source_text, state == "streaming")
        if not row:
            s.db.execute(
                "INSERT INTO native_seen VALUES(?,?,?,?,?,?)",
                (mid, stamp, version, now, now, state),
            )
        elif row["state"] != state or version != row["digest"]:
            s.db.execute(
                "UPDATE native_seen SET digest=?,observed=?,state=? WHERE id=?",
                (version, now, state, mid),
            )
        if state == "streaming":
            return
        stable_reads = (row and row["state"] == state and version == row["digest"]
                        and now - row["observed"] >= CONTENT_STABILITY_SECONDS)
        if not stable_reads:
            updated = timestamp_of(item, "updated_at")
            offset = getattr(self.client, "clock_offset", None)
            if (updated is None or offset is None or not math.isfinite(updated)
                    or updated < stamp or now + offset - updated < 0.5):
                return
        if not text and not files and not tasks:
            if not row or now - row["first_seen"] < 120:
                return
            text = "DOT 发来了一条暂不支持的消息，请到主对话查看。"
            s.event("empty_or_unsupported", mid)
        for task in tasks:
            s.db.execute("INSERT OR IGNORE INTO native_cards VALUES(?, 'new')", (task,))
        if prompt:
            s.db.execute(
                "INSERT OR IGNORE INTO native_approvals VALUES(?,?,?,'open')",
                (code, mid, packed(approval)),
            )
        direct = (
            s.db.execute(
                "SELECT 1 FROM native_direct WHERE text=? AND at BETWEEN ? AND ?",
                (text, now - 600, now),
            ).fetchone()
            if text
            else None
        )
        parts = []
        image_urls = [] if self.inline_images else None
        if text and not direct:
            fragments = self._reply_parts(text, mid, image_urls)
            parts.extend(("text", part) for part in fragments)
            s.db.execute(
                "INSERT OR IGNORE INTO native_text(source,digest) VALUES(?,?)",
                (mid, digest(text)),
            )
        if direct:
            s.event("direct_notification_matched", mid)
        parts.extend(("file", file) for file in files)
        parts.extend(("inline_image", {"url": url}) for url in image_urls or ())
        s.db.execute("UPDATE native_latency SET frozen=? WHERE source=?", (now, mid))
        latency.debug_parts(s, parts, mid, now)
        for n, (kind, body) in enumerate(parts):
            s.enqueue(mid, n, stamp, kind, body)
        s.remember_outbound_files(mid, files)
        s.db.execute("UPDATE native_seen SET state='frozen' WHERE id=?", (mid,))
        self.growth.pending.pop(mid, None)

    def _reply_parts(self, text, mid, image_urls=None):
        try:
            blocks = layout_blocks(display_math(text), render_links=_render_markdown_links,
                                   image_urls=image_urls)
            fragments = split_layout(filter_blocks(blocks, _MARKDOWN_LINKS), keep_together=_MARKDOWN_LINKS)
            return [part for part in fragments if part.strip()]
        except Exception:
            # A local rendering error must not block this room or log private text.
            if image_urls is not None:
                image_urls.clear()
        self.s.event("reply_layout_fallback", mid)
        return _legacy_parts(text)
