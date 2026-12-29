"""Offline official-mode latency. Run against each checkout with the same interpreter.

    .venv/bin/python tests/benchmark_official.py ../baseline --history 10000
    .venv/bin/python tests/benchmark_official.py . --history 10000

The clock covers synchronous engine work on temporary SQLite state, including
transactions and signing. It excludes the runtime scheduler, network, platform
and model. It never loads a user's configuration, credentials or database.
"""

import argparse
import base64
import json
import math
from pathlib import Path
import sys
import tempfile
import time


def seed(store, n, sid):
    with store._transaction():
        db = store.db
        db.executemany("""INSERT INTO messages(id,account,peer,source_id,text,created_at,context_token,state)
            VALUES(?,'test','owner',?,'sample',?,'context','replied')""",
                       ((f"m{i}", str(i), i) for i in range(n)))
        db.execute("""INSERT INTO message_work(message_id,run_id,state,updated_at)
                      SELECT id,'run_'||id,'completed',created_at FROM messages""")
        db.execute("""INSERT INTO deliveries(event_id,subscription_id,message_id,body,status,next_attempt)
                      SELECT 'evt_'||id,?,id,'{}','acknowledged',created_at FROM messages""", (sid,))
        db.execute("""INSERT INTO replies(message_id,text,client_id,status,created_at)
                      SELECT id,'ok','reply_'||id,'accepted',created_at FROM messages""")
        db.execute("""INSERT INTO attachments(id,account,peer,message_id,kind,name,descriptor,status,created_at)
                      SELECT 'att_'||id,account,peer,id,'file','sample','{}','ready',created_at
                      FROM messages WHERE rowid%20=0""")


class OfflineClient:
    def __init__(self):
        self.n = 0
        self.received = []

    def post(self, url, body, headers):
        value = json.loads(body)
        if value.get("type") == "verification":
            return 200, json.dumps({"challenge": value["challenge"]}).encode()
        self.received.append(value["data"]["message_id"])
        return 204, b""

    def poll(self, binding):
        self.n += 1
        return {"msgs": [{"message_id": self.n, "message_type": 1, "message_state": 2,
                          "from_user_id": "owner", "context_token": f"ctx{self.n}",
                          "item_list": [{"type": 1, "text_item": {"text": "sample"}}]}],
                "get_updates_buf": f"cursor{self.n}"}

    def send(self, binding, reply):
        return {"message_id": str(self.n + 1000000)}


def benchmark(store, history, count):
    from wechat_dot_bridge.events import Events
    from wechat_dot_bridge.mcp import MCPServer
    from wechat_dot_bridge.transport import WeixinWorker

    store.import_binding(dict(id="test", owner="owner", token="test", base_url="https://ilinkai.weixin.qq.com"))
    store.set_enabled(True)
    client = OfflineClient()
    events = Events(store, ["callback.example.com"], client.post)
    sub = events.subscribe({"name": "weixin.message", "arguments": {}, "delivery": {
        "mode": "webhook", "url": "https://callback.example.com/fixture",
        "secret": "whsec_" + base64.b64encode(b"offline-key" * 3).decode()}})
    server = MCPServer(store, events)
    worker = WeixinWorker(store, client)
    seed(store, history, sub["id"])

    samples = {key: [] for key in ("ingest", "event", "read_reply", "send", "total")}
    for i in range(count + 3):
        t0 = time.perf_counter()
        if not worker.poll_once() or worker.poll_added != 1:
            raise RuntimeError("unexpected poll")
        t1 = time.perf_counter()
        if not events.deliver_once() or len(client.received) != 1:
            raise RuntimeError("unexpected callback")
        t2 = time.perf_counter()
        mid = client.received.pop()
        for name, arguments in (("read_weixin_message", {}), ("reply_weixin_message", {"text": "ok"})):
            if server._call({"name": name, "arguments": {"message_id": mid, **arguments}})["isError"]:
                raise RuntimeError("unexpected tool response")
        t3 = time.perf_counter()
        sent = worker.send_once()
        t4 = time.perf_counter()
        if not sent or store.send_status(mid)["status"] != "accepted":
            raise RuntimeError("unexpected reply")
        if i >= 3:
            for values, dt in zip(samples.values(), (t1 - t0, t2 - t1, t3 - t2, t4 - t3, t4 - t0)):
                values.append(dt * 1000)

    def quantile(values, p):
        values = sorted(values)
        pos = (len(values) - 1) * p
        lo = int(pos)
        return round(values[lo] + (pos - lo) * (values[math.ceil(pos)] - values[lo]), 3)

    return {key: {"p50": quantile(v, .5), "p95": quantile(v, .95)} for key, v in samples.items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", type=Path)
    parser.add_argument("--history", type=int, default=10000)
    parser.add_argument("--samples", type=int, default=30)
    args = parser.parse_args()
    if not (args.checkout / "wechat_dot_bridge/store.py").is_file() or args.history < 0 or args.samples < 1:
        parser.error("Provide a source checkout, a nonnegative history size and a positive sample count")
    sys.path.insert(0, str(args.checkout.resolve()))
    from wechat_dot_bridge.store import Store

    with tempfile.TemporaryDirectory() as temp:
        store = Store(Path(temp) / "state")
        try:
            result = benchmark(store, args.history, args.samples)
            print(json.dumps({"offline": True, "history": args.history, "samples": args.samples, "ms": result}))
        finally:
            store.close()


if __name__ == "__main__":
    main()
