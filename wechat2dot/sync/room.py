"""Read-only room reconciliation. Socket events are wakeups, never the source of content."""

import asyncio
import math
import re
import time

from wechat_dot_bridge.message_format import split_text
from wechat2dot.dot.client import (
    PAGE_LIMIT,
    AccountChanged,
    DotClient,
    HeadSuperseded,
    DotError,
    DotProtocolError,
    attachments_of,
    in_progress,
    message_text,
    oldest_first,
    sender_of,
    timestamp_of,
)
from wechat2dot.dot.http import NetworkError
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
        self.on_wake = None
        self._history = None
        self._covered = set()
        self._retry_history = 0
        self._require_scan = False
        self._priority = None

    def prioritize(self, mid):
        """Coalesce verified DOT add signals. Content still comes only from REST."""
        if self._priority is None and isinstance(self.client, DotClient):
            self.client.interrupt_head()
        self._priority = mid

    async def close(self):
        if self._history is not None:
            self._history.cancel()
            await asyncio.gather(self._history, return_exceptions=True)
            self._history = None
            self._covered.clear()

    def _reap(self):
        if self._history is not None and self._history.done():
            finished, self._history = self._history, None
            self._covered.clear()
            finished.result()  # Propagate authentication and protocol failures.

    def _metrics(self, lane, started, pages, *, state="complete", wait=0):
        # Never include IDs, cursors, URLs or payloads in status.
        stats = self.s.get("room_scan_stats", {})
        stats[lane] = {
            "state": state, "pages": pages,
            "elapsed_ms": round((time.monotonic() - started) * 1000, 2),
            "lock_wait_ms": round(wait * 1000, 2),
        }
        self.s.put("room_scan_stats", stats)

    async def read(self, full=False):
        """Strong read for setup and explicit POST verification."""
        return await self._read(full, live=False)

    async def read_live(self, full=False):
        """Reconcile the contiguous head, deferring only known older pages."""
        return await self._read(full, live=True)

    async def _read(self, full, live):
        started = time.monotonic()
        async with self.lock:
            wait = time.monotonic() - started
            self._reap()
            if self._retry_history and time.monotonic() >= self._retry_history:
                full = True
            b, s = self.b, self.s
            baseline, head = s.get("baseline"), s.get("head")
            pending = {r[0] for r in s.db.execute(
                "SELECT id FROM native_seen WHERE state IN ('streaming','observing')"
            )}
            late = {r[0] for r in s.db.execute("SELECT source FROM native_late_files_pending")}
            required = pending | late
            fetched, pages, cursor = await self._pages(
                b, baseline, head if live or not full else None,
                set() if live else required, live=live,
            )
            # Never advance across a gap. A nonempty cursor here means the saved
            # anchor was actually present, even when a reconnect spans many pages.
            missing = {
                key for key in pending if key not in fetched or fetched[key].get("deleted_at")
            }
            self._reap()  # History may have failed during the head request.
            if self._history is not None:
                if not cursor:
                    # A newer, complete observation supersedes the whole
                    # background snapshot, including rows now absent.
                    await self.close()
                else:
                    self._covered.update(fetched)
                    self._require_scan |= full
            verify = full or (live and bool(missing))
            needs_history = bool(cursor and (verify or not late.issubset(fetched)))
            self._apply(
                b, baseline, fetched,
                late.intersection(fetched) if needs_history else late,
                missing if verify and not cursor else set(), update_head=True,
            )
            self._metrics("live" if live else "strong", started, pages, wait=wait)
            if not cursor and full:
                self._retry_history = 0
            if (needs_history and self._history is None
                    and time.monotonic() >= self._retry_history):
                self._require_scan = full
                self._covered = set()
                self._history = asyncio.create_task(
                    self._backfill(b, baseline, cursor, set(fetched), missing, late - fetched.keys())
                )
            return len(fetched)

    async def _page(self, b, before, limit=PAGE_LIMIT, *, interruptible=False):
        options = {"live_head": True} if interruptible and isinstance(self.client, DotClient) else {}
        page = await self.client.messages(
            b.room_id, limit, before=before, account_id=b.account_id, **options
        )
        for item in page:
            if not isinstance(item, dict):
                raise DotProtocolError("unrecognized room message")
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
        return page

    async def _first_page(self, b, head):
        if self._priority is None:
            try:
                return await self._page(b, None, interruptible=True), False
            except HeadSuperseded:
                pass
        target, self._priority = self._priority, None
        started = time.monotonic()
        page = await self._page(b, None, limit=4)
        hit = any(item["id"] == head for item in page) and any(
            item["id"] == target and not item.get("deleted_at")
            and sender_of(item) in b.dot_members for item in page
        )
        self._metrics("priority", started, 1, state="hit" if hit else "fallback")
        if hit:
            return page, True
        # One uninterruptible fallback makes forward progress even in a burst.
        return await self._page(b, None), False

    async def _pages(self, b, baseline, head, required, *, before=None, exclude=(), live=False):
        fetched = {}
        pages = 0
        link_time = None
        while True:
            if live and before is None and baseline is not None and head:
                page, priority = await self._first_page(b, head)
                if priority:
                    # A short snapshot never proves absence outside its range.
                    return {item["id"]: item for item in page}, 1, page[0]["id"]
            else:
                page = await self._page(b, before)
            pages += 1
            if not page:
                break
            oldest = page[0]["id"]
            if oldest in fetched or oldest in exclude:
                raise DotProtocolError("room pagination did not advance")
            fetched.update((item["id"], item) for item in page if item["id"] not in exclude)
            if len(page) < PAGE_LIMIT:
                break
            if baseline is None:
                if link_time is None:
                    link_time = timestamp_of(page[-1])
                if timestamp_of(page[0]) < link_time:
                    break
            elif timestamp_of(page[0]) < baseline["time"]:
                break
            elif head in fetched and required.issubset(fetched):
                return fetched, pages, oldest
            before = oldest
            # Some clients can return cached pages without yielding.
            await asyncio.sleep(0)
        return fetched, pages, None

    def _still_bound(self, b, baseline):
        return (self.b == b and self.s.get("baseline") == baseline
                and not self.s.get("protocol_stop")
                and self.s.get("dot_error") not in ("auth_required", "account_changed"))

    async def _check_pending(self, b, baseline, missing, late):
        # An old streaming message can be thousands of pages from the head.
        # Look just before its nearest known successor. Only a positive match
        # is usable; a vanished or invalid cursor must fall back to a scan.
        targets = missing | late
        if len(targets) != 1:
            return False
        key = next(iter(targets))
        anchor = self.s.db.execute(
            """SELECT id FROM native_seen WHERE state!='removed'
               AND stamp>(SELECT stamp FROM native_seen WHERE id=?)
               ORDER BY stamp LIMIT 1""", (key,),
        ).fetchone()
        if not anchor:
            return False
        try:
            page = await self._page(b, anchor[0])
        except (DotProtocolError, AccountChanged):
            raise
        except DotError:
            return False
        item = next((it for it in page if it["id"] == key), None)
        if (not item or item.get("deleted_at") or sender_of(item) not in b.dot_members
                or timestamp_of(item) < baseline["time"] or key in baseline["ids"]):
            return False
        async with self.lock:
            if not self._still_bound(b, baseline) or key in self._covered:
                return False
            self._apply(b, baseline, {key: item}, late.copy(), set(), update_head=False)
            self._covered.add(key)
        return True

    async def _backfill(self, b, baseline, cursor, front, missing, late):
        started = time.monotonic()
        self._metrics("history", started, 0, state="running")
        pages, wait = 0, 0
        try:
            # Network I/O for old pages never holds the live reader's lock.
            if await self._check_pending(b, baseline, missing - front, late):
                pages = 1
                if not self._require_scan and not missing.intersection(front):
                    self._metrics("history", started, pages, state="targeted")
                    return
            fetched, scanned, _ = await self._pages(
                b, baseline, None, set(), before=cursor, exclude=front,
            )
            pages += scanned
            ordered = oldest_first(list(fetched.values()))
            # Only a successful scan reaching the baseline may establish absence.
            missing.difference_update(i["id"] for i in ordered if not i.get("deleted_at"))
            for start in range(0, len(ordered) + 1, PAGE_LIMIT):
                queued = time.monotonic()
                async with self.lock:
                    wait += time.monotonic() - queued
                    if not self._still_bound(b, baseline):
                        self._retry_history = time.monotonic()
                        self._metrics("history", started, pages, state="superseded", wait=wait)
                        return
                    # A newer live read wins over every stale snapshot, including
                    # deletion and attachment observations, and owns the head.
                    batch = {i["id"]: i for i in ordered[start:start + PAGE_LIMIT]
                             if i["id"] not in self._covered}
                    final = start + PAGE_LIMIT >= len(ordered)
                    check_late = late - self._covered if final else late.intersection(batch)
                    self._apply(
                        b, baseline, batch, check_late,
                        missing - self._covered if final else set(), update_head=False,
                    )
                    late.difference_update(batch)
                    if final:
                        break
                await asyncio.sleep(0)
            self._retry_history = 0
            self._metrics("history", started, pages, wait=wait)
        except asyncio.CancelledError:
            self._metrics("history", started, pages, state="cancelled", wait=wait)
            raise
        except Exception as exc:
            if isinstance(exc, NetworkError) or (
                isinstance(exc, DotError) and not isinstance(exc, (AccountChanged, DotProtocolError))
            ):
                # A transient failure on an old page must not stall a healthy head.
                self._retry_history = time.monotonic() + 30
                self._metrics("history", started, pages, state="retry", wait=wait)
                self.s.event("history_read_retry")
                return
            self._retry_history = time.monotonic()
            self._metrics("history", started, pages, state="failed", wait=wait)
            if self.on_wake:
                self.on_wake()
            raise

    def _apply(self, b, baseline, fetched, late_pending, pending, *, update_head):
        s = self.s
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
                for mid in late_pending:
                    s.clear_late_file_candidate(mid)
            for mid in pending:
                candidate = fetched.get(mid)
                if candidate is None or candidate.get("deleted_at"):
                    removed = s.db.execute(
                        """UPDATE native_seen SET state='removed' WHERE id=?
                           AND state IN ('observing','streaming')""", (mid,),
                    ).rowcount
                    if removed:
                        s.event("source_message_removed", mid)
                        self.growth.pending.pop(mid, None)
                        if s.on_enqueue:
                            s.on_enqueue()
            if update_head:
                if items:
                    s.put("head", items[-1]["id"])
                s.put("dot_ok", now)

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
        latency.relation(s, mid, item)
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
