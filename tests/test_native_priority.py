"""Ordered native delivery under slow pagination and pre-send media work."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from wechat2dot.dot.client import Binding, DotProtocolError, PAGE_LIMIT
from wechat2dot.dot.http import NetworkError
from wechat2dot.sync.room import RoomReader
from wechat2dot.sync.store import NativeStore, digest, packed
from wechat2dot.weixin import Outgoing

B = Binding("account", "dot", "room", ("agent",), ("owner",), "DOT")
BASE = 1800000000


class PriorityTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.now = BASE + 400
        self.s = NativeStore(Path(tmp.name).resolve() / "state", clock=lambda: self.now)
        self.addCleanup(self.s.close)
        self.s.import_binding(
            dict(id="wx", owner="me", token="fake", base_url="https://ilinkai.weixin.qq.com")
        )
        self.s.set_enabled(True)
        self.s.pin(B)
        self.s.ingest(
            "wx",
            [
                dict(
                    source_id="owner",
                    peer="me",
                    text="input",
                    created_at=BASE,
                    received_at=BASE,
                    context_token="test",
                )
            ],
            "one",
        )
        self.calls = []
        self.dot = SimpleNamespace(messages=self.messages, clock_offset=0)
        self.reader = RoomReader(self.s, self.dot, B)
        self.addAsyncCleanup(self.reader.close)
        self.out = Outgoing(self.s, self.dot, B, client=self)
        self.addAsyncCleanup(self.out.close)
        self.pages = []
        self.items = []
        self.gate = None

    def send(self, binding, reply):
        self.calls.append(reply)
        return {"message_id": str(len(self.calls))}

    def add(self, n):
        self.items.append(
            dict(
                id=f"d{n}",
                account_user_id="agent",
                created_at=BASE + n,
                updated_at=BASE + n,
                content={"text": f"answer-{n}"},
            )
        )

    def history(self, head=69):
        for n in range(1, 71):
            self.add(n)
        self.s.put("baseline", {"time": BASE + 1, "ids": ["d1"]})
        self.s.put("head", f"d{head}")
        self.s.db.executemany(
            "INSERT INTO native_seen VALUES (?,?,?,?,?, 'frozen')",
            (
                (f"d{n}", BASE + n, digest(packed([f"answer-{n}", [], []])), BASE + n, BASE + n)
                for n in range(2, head + 1)
            ),
        )

    async def messages(self, room, limit, before, account_id):
        self.pages.append(before)
        end = (
            next(i for i, x in enumerate(self.items) if x["id"] == before)
            if before
            else len(self.items)
        )
        page = self.items[max(0, end - limit) : end]
        if self.gate and before:
            self.entered.set()
            await self.gate.wait()
        return page

    def block_tail(self):
        self.gate = asyncio.Event()
        self.entered = asyncio.Event()

    def sources(self):
        return [r[0] for r in self.s.db.execute("SELECT source FROM native_out ORDER BY stamp")]

    def state(self, key):
        return self.s.db.execute("SELECT state FROM native_seen WHERE id=?", (key,)).fetchone()[0]

    async def test_live_read_preempts_history_and_reconnects_coalesce(self):
        self.history()
        self.block_tail()
        await self.reader.read_live(full=True)
        self.assertEqual(self.sources(), ["d70"])
        await asyncio.wait_for(self.entered.wait(), 1)
        task = self.reader._history
        self.add(71)
        await asyncio.wait_for(self.reader.read_live(full=True), 1)
        self.assertIs(task, self.reader._history)
        self.assertEqual(self.sources(), ["d70", "d71"])
        self.gate.set()
        await asyncio.wait_for(task, 1)
        self.assertEqual(self.s.get("head"), "d71")
        self.assertEqual(self.sources(), ["d70", "d71"])
        self.assertEqual(self.s.get("room_scan_stats")["live"]["pages"], 1)
        self.assertEqual(self.s.get("room_scan_stats")["history"]["pages"], 2)
        self.assertNotIn("answer", str(self.s.get("room_scan_stats")))

    async def test_newer_page_wins_during_sweep(self):
        self.history()
        self.block_tail()
        self.s.db.execute("UPDATE native_seen SET state='streaming' WHERE id='d30'")
        self.items[29] = dict(self.items[29], status="streaming")
        await self.reader.read_live(full=True)
        await asyncio.wait_for(self.entered.wait(), 1)
        # A strong read sees a later, completed version during the old scan.
        gate, self.gate = self.gate, None
        self.items[29] = dict(self.items[29], status="done", content={"text": "new-text"})
        await asyncio.wait_for(self.reader.read(full=True), 1)
        gate.set()
        self.assertIsNone(self.reader._history)
        self.assertEqual(self.state("d30"), "frozen")
        self.assertEqual(self.sources(), ["d30", "d70"])
        self.assertEqual(self.s.get("head"), "d70")

    async def test_gap_holds_head_until_coverage_and_preserves_order(self):
        self.history(head=35)
        self.block_tail()
        read = asyncio.create_task(self.reader.read_live(full=True))
        await asyncio.wait_for(self.entered.wait(), 1)
        self.assertEqual(self.s.get("head"), "d35")
        self.assertFalse(self.sources())
        self.gate.set()
        await read
        self.assertEqual(self.s.get("room_scan_stats")["live"]["pages"], 2)
        self.assertEqual(self.sources(), [f"d{i}" for i in range(36, 71)])
        await self.reader._history
        self.assertEqual(self.s.get("head"), "d70")

    async def test_protocol_error_on_later_page_does_not_remove_old_pending(self):
        self.history()
        self.s.db.execute("UPDATE native_seen SET state='streaming' WHERE id='d2'")
        self.items.pop(1)
        self.items[1] = dict(self.items[1], content=None)
        self.reader.on_wake = asyncio.Event().set
        await self.reader.read_live(full=True)
        with self.assertRaises(DotProtocolError):
            await self.reader._history
        with self.assertRaises(DotProtocolError):
            await self.reader.read_live()
        self.assertEqual(self.state("d2"), "streaming")
        self.assertEqual(self.s.get("room_scan_stats")["history"]["state"], "failed")

    async def test_failure_or_cancellation_is_not_deletion(self):
        self.history()
        self.items.pop(1)
        self.s.db.execute("UPDATE native_seen SET state='streaming' WHERE id='d2'")
        self.block_tail()
        await self.reader.read_live(full=True)
        await asyncio.wait_for(self.entered.wait(), 1)
        await self.reader.close()
        self.assertEqual(self.state("d2"), "streaming")
        self.gate.set()
        self.dot.messages = AsyncMock(side_effect=[self.items[-PAGE_LIMIT:], NetworkError()])
        await self.reader.read_live(full=True)
        await self.reader._history
        self.assertEqual(self.state("d2"), "streaming")
        self.assertEqual(self.s.get("room_scan_stats")["history"]["state"], "retry")
        self.assertFalse(await self.out.tick())
        self.assertEqual(self.s.get("outbox_block")["reason"], "prior_unfinished")
        self.dot.messages = self.messages
        await self.reader.read(full=True)
        self.assertEqual(self.state("d2"), "removed")
        self.assertTrue(await self.out.tick())
        self.assertEqual(self.calls[0]["text"], "answer-70")

    async def test_one_old_pending_needs_only_its_neighbour_and_never_passes_stream(self):
        self.history()
        self.items[1]["status"] = "streaming"
        self.s.db.execute("UPDATE native_seen SET state='streaming' WHERE id='d2'")
        await self.reader.read_live()
        await self.reader._history
        self.assertEqual(self.pages, [None, "d3"])
        self.assertFalse(await self.out.tick())
        self.items[1]["status"] = "done"
        await self.reader.read_live()
        await self.reader._history
        self.assertEqual(self.pages, [None, "d3", None, "d3"])
        self.assertEqual(self.sources(), ["d2", "d70"])
        await self.out.tick()
        await self.out.tick()
        self.assertEqual([c["text"] for c in self.calls], ["answer-2", "answer-70"])

    def queue_media(self):
        self.s.enqueue("file-source", 0, self.now, "file", {"name": "sample", "file_id": "f"})
        self.s.enqueue("file-source", 1, self.now, "text", "next-part")
        self.s.enqueue("other", 0, self.now + 1, "text", "independent")

    async def test_failed_download_allows_only_unrelated_text_to_pass(self):
        self.queue_media()
        self.dot.download_file = AsyncMock(
            side_effect=[NetworkError(), (b"data", "x", "image/png")]
        )
        await self.out.tick()
        self.assertTrue(await self.out.tick())
        self.assertEqual(self.calls[0]["text"], "independent")
        self.assertEqual(self.s.get("outbox_block")["reason"], "attachment_retry")
        self.assertFalse(await self.out.tick())
        self.now += 31
        await self.out.tick()
        await self.out.tick()
        self.assertEqual(self.calls[1]["attachment"]["data"], b"data")
        self.assertEqual(self.calls[2]["text"], "next-part")
        self.assertEqual(self.dot.download_file.await_count, 2)

    async def test_slow_media_allows_text_without_parallel_network_writes(self):
        self.queue_media()
        gate, wake = asyncio.Event(), asyncio.Event()
        self.out.media_wake = wake.set

        async def slow(*args):
            await gate.wait()
            return b"media", "photo", "image/png"

        self.dot.download_file = AsyncMock(side_effect=slow)
        await asyncio.wait_for(self.out.tick(), 1)
        self.assertFalse(self.calls)
        await asyncio.wait_for(self.out.tick(), 1)
        self.assertEqual(self.calls[0]["text"], "independent")
        gate.set()
        await asyncio.wait_for(wake.wait(), 1)
        self.s.put("wx_retry", self.now + 1)
        self.assertFalse(await self.out.tick())
        self.now += 2
        await self.out.tick()
        self.assertEqual(self.calls[1]["attachment"]["data"], b"media")
        self.assertEqual(self.dot.download_file.await_count, 1)

    async def test_inflight_media_shutdown_no_send_claim(self):
        self.queue_media()
        self.out.media_wake = asyncio.Event().set

        async def wait(*args):
            await asyncio.Event().wait()

        self.dot.download_file = AsyncMock(side_effect=wait)
        await self.out.tick()
        await self.out.close()
        self.assertFalse(self.calls)
        self.assertEqual(self.s.db.execute("SELECT sum(attempts) FROM native_out").fetchone()[0], 0)

    async def test_send_retry_barrier_cannot_be_bypassed(self):
        self.queue_media()
        self.s.db.execute(
            "UPDATE native_out SET retry=?,attempts=1 WHERE kind='file'", (self.now + 5,)
        )
        self.assertFalse(await self.out.tick())
        self.assertEqual(self.s.get("outbox_block")["reason"], "send_retry")
        self.assertFalse(self.calls)
