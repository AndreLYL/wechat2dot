"""Socket wakeups may supersede a single idempotent GET, never a write or auth refresh."""

import asyncio
import tempfile
import unittest
from pathlib import Path

from wechat2dot.dot.client import Binding, DotClient, PAGE_LIMIT
from wechat2dot.dot.http import Response
from wechat2dot.sync.room import RoomReader
from wechat2dot.sync.store import NativeStore, digest, packed

B = Binding("account", "dot", "room", ("agent",), ("owner",), "DOT")
BASE = 1800000000
HEAD = (PAGE_LIMIT, None)
QUICK = (4, None)


class Gate:
    def __init__(self):
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = False

    async def wait(self):
        self.entered.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


class EventPriority(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.s = NativeStore(Path(tmp.name).resolve() / "state", clock=lambda: BASE + 400)
        self.addCleanup(self.s.close)
        self.s.import_binding(
            dict(id="wx", owner="me", token="fixture", base_url="https://ilinkai.weixin.qq.com")
        )
        self.s.set_enabled(True)
        self.s.pin(B)
        self.client = DotClient(self, self)
        self.client.clock_samples.append(0)
        self.reader = RoomReader(self.s, self.client, B)
        self.addAsyncCleanup(self.reader.close)
        self.items = []
        self.gates = {}
        self.requests = []
        self.reject_once = False
        self.quick_override = None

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

    def seed(self, head=69, count=70):
        for i in range(1, count + 1):
            self.add(i)
        self.s.put("baseline", {"time": BASE + 1, "ids": ["d1"]})
        self.s.put("head", f"d{head}")
        self.s.db.executemany(
            "INSERT INTO native_seen VALUES (?,?,?,?,?, 'frozen')",
            (
                (f"d{i}", BASE + i, digest(packed([f"answer-{i}", [], []])), BASE + i, BASE + i)
                for i in range(2, head + 1)
            ),
        )

    def sources(self):
        return [r[0] for r in self.s.db.execute("SELECT source FROM native_out ORDER BY rowid")]

    def state(self, key):
        return self.s.db.execute("SELECT state FROM native_seen WHERE id=?", (key,)).fetchone()[0]

    async def block(self, key, action):
        gate = self.gates[key] = Gate()
        self.addCleanup(gate.release.set)
        task = asyncio.create_task(action)
        await asyncio.wait_for(gate.entered.wait(), 1)
        return gate, task

    async def pause(self, key):
        gate = self.gates.pop(key, None)
        if gate:
            await gate.wait()

    async def access(self):
        await self.pause("access")
        return "fixture", B.account_id

    async def refreshed_access(self, token):
        await self.pause("refresh")
        return "rotated", B.account_id

    async def request(self, method, url, *, params, **kwargs):
        if method == "POST":
            await self.pause("post")
            return Response(201, {"id": "owner-message"}, {})
        self.assertEqual(method, "GET")
        limit, before = int(params["limit"]), params.get("before")
        self.requests.append((limit, before))
        await self.pause((limit, before))
        if self.reject_once:
            self.reject_once = False
            return Response(401, {}, {})
        end = next((i for i, it in enumerate(self.items) if it["id"] == before), len(self.items))
        page = self.items[max(0, end - limit) : end]
        if limit == 4 and self.quick_override is not None:
            page = self.quick_override
        return Response(200, {"items": page}, {})

    async def test_verified_snapshot_is_idempotent_and_only_uses_rest_content(self):
        self.seed()
        self.reader.prioritize("d70")
        await self.reader.read_live()
        self.assertEqual(self.requests, [QUICK])
        self.assertEqual(self.s.get("head"), "d70")
        self.assertEqual(self.sources(), ["d70"])
        self.assertEqual(
            self.s.db.execute("SELECT body FROM native_out").fetchone()[0], '"answer-70"'
        )
        self.reader.prioritize("d70")
        await self.reader.read_live()
        await self.reader.read_live()
        self.assertEqual(self.sources(), ["d70"])

    async def test_target_must_be_visible_non_deleted_and_from_dot_before_advancing(self):
        self.seed()
        # The small page is stale, or carries the wrong sender. The full
        # response cannot yet see d70 either, so head must remain at d69.
        target = self.items.pop()
        for stale in (
            None,
            dict(target, deleted_at=BASE + 80),
            dict(target, account_user_id="owner"),
        ):
            with self.subTest(case=stale and stale.get("account_user_id")):
                self.quick_override = self.items[-3:] + ([stale] if stale else [])
                self.reader.prioritize("d70")
                await self.reader.read_live()
                self.assertEqual(self.requests[-2:], [QUICK, HEAD])
                self.assertEqual(self.s.get("head"), "d69")
                self.assertFalse(self.sources())
        self.quick_override = None
        self.items.append(target)
        await self.reader.read_live()
        self.assertEqual(self.sources(), ["d70"])

    async def test_missing_anchor_falls_back_and_spans_gap_in_order(self):
        self.seed(head=35)
        self.reader.prioritize("d70")
        await self.reader.read_live()
        self.assertEqual(self.requests, [QUICK, HEAD, (PAGE_LIMIT, "d39")])
        self.assertEqual(self.sources(), [f"d{i}" for i in range(36, 71)])
        self.assertEqual(self.s.get("head"), "d70")

    async def test_first_baseline_excludes_existing_content_even_when_prioritized(self):
        for n in range(1, 10):
            self.add(n)
        self.reader.prioritize("d9")
        await self.reader.read_live(full=True)
        self.assertEqual(self.requests, [HEAD])
        self.assertEqual(self.s.get("baseline")["ids"], ["d9"])
        self.assertFalse(self.sources())

    async def test_slow_live_get_yields_to_event_without_cancelling_post(self):
        self.seed()
        write_gate, write = await self.block(
            "post", self.client.send(B.room_id, "fixture", "request", B.account_id)
        )
        gate, read = await self.block(HEAD, self.reader.read_live())
        self.reader.prioritize("d70")
        await asyncio.wait_for(read, 1)
        self.assertTrue(gate.cancelled)
        self.assertFalse(write.done())
        self.assertFalse(write_gate.cancelled)
        self.assertEqual(self.requests, [HEAD, QUICK])
        self.assertEqual(self.sources(), ["d70"])
        write_gate.release.set()
        self.assertEqual((await asyncio.wait_for(write, 1)).status, 201)

    async def test_auth_access_and_rotation_cannot_be_interrupted(self):
        self.seed()
        for phase in ("access", "refresh"):
            with self.subTest(phase=phase):
                self.reject_once = phase == "refresh"
                gate, task = await self.block(
                    phase, self.client.messages(B.room_id, account_id=B.account_id, live_head=True)
                )
                self.client.interrupt_head()
                gate.release.set()
                result = await asyncio.wait_for(task, 1)
                self.assertFalse(gate.cancelled)
                self.assertEqual(result[-1]["id"], "d70")

    async def test_strong_verification_read_is_never_interrupted(self):
        self.seed()
        gate, read = await self.block(HEAD, self.reader.read(full=True))
        self.reader.prioritize("d70")
        gate.release.set()
        await asyncio.wait_for(read, 1)
        self.assertFalse(gate.cancelled)
        self.assertNotIn(QUICK, self.requests)
        self.assertEqual(self.sources(), ["d70"])

    async def test_event_during_second_page_does_not_cancel_or_skip_gap(self):
        self.seed(head=35)
        gate, read = await self.block((PAGE_LIMIT, "d39"), self.reader.read_live())
        self.add(71)
        self.reader.prioritize("d71")
        self.assertEqual(self.s.get("head"), "d35")
        self.assertFalse(self.sources())
        gate.release.set()
        await asyncio.wait_for(read, 1)
        self.assertFalse(gate.cancelled)
        await self.reader.read_live()
        self.assertEqual(self.sources(), [f"d{i}" for i in range(36, 72)])

    async def test_quick_page_is_not_preempted_again_by_burst(self):
        self.seed()
        self.reader.prioritize("d70")
        gate, read = await self.block(QUICK, self.reader.read_live())
        self.add(71)
        self.reader.prioritize("d71")
        gate.release.set()
        await asyncio.wait_for(read, 1)
        self.assertFalse(gate.cancelled)
        await self.reader.read_live()
        self.assertEqual(self.sources(), ["d70", "d71"])

    async def test_new_signal_cannot_starve_the_fallback_after_a_miss(self):
        self.seed()
        self.reader.prioritize("d71")
        gate, read = await self.block(HEAD, self.reader.read_live())
        self.assertEqual(self.requests, [QUICK, HEAD])
        self.add(71)
        self.reader.prioritize("d71")
        gate.release.set()
        await asyncio.wait_for(read, 1)
        self.assertFalse(gate.cancelled)
        await self.reader.read_live()
        self.assertEqual(self.sources(), ["d70", "d71"])

    async def test_priority_page_keeps_oldest_cursor_for_new_full_sweep(self):
        self.seed()
        self.reader.prioritize("d70")
        await self.reader.read_live(full=True)
        self.assertEqual(self.sources(), ["d70"])
        await asyncio.wait_for(self.reader._history, 1)
        self.assertEqual(
            self.requests, [QUICK, (PAGE_LIMIT, "d67"), (PAGE_LIMIT, "d35"), (PAGE_LIMIT, "d3")]
        )
        self.assertEqual(self.sources(), ["d70"])
        self.assertEqual(self.s.get("head"), "d70")

    async def test_shutdown_cancellation_propagates_even_if_an_event_was_racing(self):
        self.seed()
        gate, read = await self.block(HEAD, self.reader.read_live())
        self.reader.prioritize("d70")
        read.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(read, 1)
        self.assertTrue(gate.cancelled)
        self.assertEqual(self.requests, [HEAD])
        self.assertEqual(self.s.get("head"), "d69")
        self.assertFalse(self.sources())

    async def test_four_items_are_not_a_complete_scan_or_a_reason_to_cancel_history(self):
        self.seed()
        self.s.db.execute("UPDATE native_seen SET state='streaming' WHERE id='d2'")
        self.items.pop(1)
        gate = self.gates[PAGE_LIMIT, "d39"] = Gate()
        await self.reader.read_live(full=True)
        await asyncio.wait_for(gate.entered.wait(), 1)
        task = self.reader._history
        self.add(71)
        self.reader.prioritize("d71")
        await asyncio.wait_for(self.reader.read_live(), 1)
        self.assertEqual(self.requests[-1], QUICK)
        self.assertIs(task, self.reader._history)
        self.assertFalse(gate.cancelled)
        self.assertEqual(self.state("d2"), "streaming")
        self.assertEqual(self.sources(), ["d70", "d71"])
        gate.release.set()
        await asyncio.wait_for(task, 1)
        self.assertEqual(self.state("d2"), "removed")
        self.assertEqual(self.s.get("head"), "d71")
