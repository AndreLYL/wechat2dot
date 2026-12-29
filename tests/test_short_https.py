"""Short iLink exchanges use HTTPCore framing with either fake or loopback TLS.

Run a local-only timing sample with:
    PYTHONPATH=. python tests/test_short_https.py --benchmark
To compare versions, point PYTHONPATH at an unmodified checkout instead.
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import http.server
import json
from pathlib import Path
import shutil
import socket
import ssl
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from network_fixtures import FakeSocket, FakeTimer
from wechat_dot_bridge import net_transport as net
from wechat_dot_bridge import transport
from wechat_dot_bridge.errors import BridgeError

IP = "8.8.8.8"
HOST = "test-fixture.weixin.qq.com"
ACCOUNT = dict(
    id="test-bot",
    owner="test-owner",
    token="fixture-not-real",
    base_url="https://" + HOST,
)
REPLY = dict(
    peer="test-owner", client_id="fixture", context_token="context", text="hello"
)
ACK = b'{"ret":0,"message_id":"ack","typing_ticket":"ticket"}'
WIRE = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(ACK) + ACK


class ShortPosts(unittest.TestCase):
    def setUp(self):
        net.reset_cancellation()
        self.addCleanup(net.reset_cancellation)
        self.addCleanup(net.cancel_all)
        self.client = transport.IlinkClient()
        self.opened = []
        self.now = 100.0
        self.wire = WIRE
        self.on_write = None
        FakeTimer.instances = []
        context = Mock()
        context.wrap_socket.side_effect = self.wrap
        patches = self.enterContext(ExitStack())
        self.resolve = patches.enter_context(
            patch.object(transport, "_resolve_public", return_value=IP)
        )
        patches.enter_context(patch.object(transport, "NETWORK_DNS", "system"))
        patches.enter_context(
            patch.object(net.socket, "socket", side_effect=fake_socket_factory)
        )
        patches.enter_context(
            patch.object(net.ssl, "create_default_context", return_value=context)
        )
        patches.enter_context(patch.object(net.threading, "Timer", FakeTimer))
        patches.enter_context(
            patch.object(net.time, "monotonic", side_effect=lambda: self.now)
        )
        patches.enter_context(
            patch.object(net.select, "select", return_value=([], [], []))
        )

    def wrap(self, raw, server_hostname, **_):
        stream = FakeSocket(b"")
        stream.host = server_hostname
        stream.pending = lambda: 0
        write = stream.sendall

        def send(data):
            write(data)
            if data.startswith(b"{"):
                stream.response = self.wire
                if self.on_write:
                    self.on_write(stream)

        stream.sendall = send
        self.opened.append(stream)
        return stream

    def send(self, binding=ACCOUNT):
        return self.client.send(binding, dict(REPLY, peer=binding["owner"]))

    def test_reuse_short_posts_without_lending_connection_to_long_poll(self):
        self.client.typing_ticket(ACCOUNT, "context")
        self.client.send_typing(ACCOUNT, "ticket", 1)
        self.client.poll(ACCOUNT)
        self.send()
        self.assertEqual(self.resolve.call_count, 4)
        self.assertEqual(
            self.client.connection_stats(),
            dict(short_requests=3, short_reused=2, send_requests=1, send_reused=1),
        )
        self.assertEqual(len(self.opened), 2)
        short, poll = self.opened
        self.assertTrue(poll.closed)
        self.assertEqual(b"".join(short.sent).count(b"POST "), 3)
        self.assertNotIn(b"getupdates", b"".join(short.sent))
        self.assertIn(b"getupdates", b"".join(poll.sent))
        self.client.cancel()
        self.assertTrue(short.closed)

    def test_binding_rotation_hostname_and_pinned_address_never_share_tls(self):
        binding = ACCOUNT
        self.send(binding)
        for change in (
            dict(token="other"),
            dict(id="other"),
            dict(owner="other"),
            dict(base_url="https://another.weixin.qq.com"),
        ):
            previous = self.opened[-1]
            binding = dict(binding, **change)
            self.send(binding)
            self.assertTrue(previous.closed)
        self.assertEqual(self.opened[-1].host, "another.weixin.qq.com")
        self.resolve.return_value = "1.1.1.1"
        self.send(binding)
        self.assertEqual(len(self.opened), 6)
        self.resolve.return_value = "127.0.0.1"
        with self.assertRaises(BridgeError):
            self.send(binding)
        self.assertEqual(len(self.opened), 6)

    def test_shortest_doh_ttl_expires_even_if_address_unchanged(self):
        with (
            patch.object(transport, "NETWORK_DNS", "google"),
            patch.object(
                transport, "_resolve_endpoint", return_value=(IP, 1)
            ) as resolver,
        ):
            self.send()
            self.now += 0.5
            self.send()
            self.now += 0.5
            self.send()
            self.assertEqual(resolver.call_count, 2)
            self.assertEqual(len(self.opened), 2)

    def test_do_not_keep_a_busy_connection_forever(self):
        for _ in range(11):
            self.send()
            self.now += 3
        self.assertEqual(len(self.opened), 2)
        self.assertEqual(self.client.connection_stats()["send_reused"], 9)

    def test_reused_connection_has_fresh_absolute_deadline(self):
        self.client.typing_ticket(ACCOUNT, "context")
        self.now += 3
        self.on_write = lambda _: setattr(self, "now", self.now + 3)
        self.assertEqual(self.send()["message_id"], "ack")
        self.assertEqual(len(self.opened), 1)
        self.on_write = lambda _: setattr(self, "now", self.now + 16)
        with self.assertRaisesRegex(BridgeError, "^network_timeout$") as raised:
            self.send()
        self.assertNotIsInstance(raised.exception, transport.TransientPreSendError)
        self.assertTrue(self.opened[-1].closed)
        self.assertEqual(self.client.connection_stats()["send_requests"], 1)

    def test_cancelled_timer_and_late_cancel_cannot_abort_next_borrower(self):
        self.send()
        deadline, expiry = FakeTimer.instances
        self.on_write = lambda _: deadline.fire()
        self.now += 3
        self.send()
        expiry.fire()
        self.assertEqual(len(self.opened), 1)
        self.assertFalse(self.opened[0].closed)
        self.now += 4
        self.send()
        self.assertTrue(self.opened[0].closed)
        self.assertEqual(len(self.opened), 2)
        FakeTimer.instances[-1].fire()
        self.assertTrue(self.opened[-1].closed)

    def test_assume_closed_when_readable_and_reject_unsolicited_bytes(self):
        self.send()
        self.opened[-1].pending = lambda: 1
        self.wire = WIRE + WIRE
        self.send()
        self.assertEqual(self.client.connection_stats()["short_reused"], 0)
        self.assertEqual(len(self.opened), 2)
        self.assertTrue(all(conn.closed for conn in self.opened))
        self.wire = (
            b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\n\r\n"
        )
        self.assertEqual(self.send(), {})
        self.assertTrue(self.opened[-1].closed)

    def test_write_failure_on_reuse_is_uncertain_never_reconnected(self):
        self.send()

        def fail(_):
            raise TimeoutError()

        self.on_write = fail
        with self.assertRaises(BridgeError) as raised:
            self.send()
        self.assertNotIsInstance(raised.exception, transport.TransientPreSendError)
        self.assertEqual(raised.exception.code, "network_timeout")
        self.assertEqual(len(self.opened), 1)
        self.assertEqual(b"".join(self.opened[0].sent).count(b'"client_id"'), 2)
        self.assertTrue(self.opened[0].closed)

    def test_parallel_requests_cannot_share_an_active_socket(self):
        self.send()
        waiting = threading.Barrier(2, timeout=2)
        self.on_write = lambda _: waiting.wait()
        with ThreadPoolExecutor(2) as threads:
            jobs = [threads.submit(self.send) for _ in range(2)]
            for job in jobs:
                self.assertEqual(job.result()["ret"], 0)
        self.assertEqual(len(self.opened), 2)
        self.assertEqual(sum(conn.closed for conn in self.opened), 1)
        net.cancel_all()
        self.assertTrue(all(conn.closed for conn in self.opened))

    def test_cancellation_during_reuse_ends_this_exchange_only(self):
        self.send()
        self.on_write = lambda _: net.cancel_all()
        with self.assertRaisesRegex(BridgeError, "^network_cancelled$"):
            self.send()
        self.assertEqual(len(self.opened), 1)
        self.assertTrue(self.opened[-1].closed)
        net.reset_cancellation()
        self.on_write = None
        self.assertEqual(self.send()["message_id"], "ack")
        self.assertEqual(len(self.opened), 2)


def fake_socket_factory(*args, **kwargs):
    return FakeSocket()


class _Echo(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def log_message(self, *args):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.server.requests += 1
        self.send_response(200)
        self.send_header("Content-Length", str(len(ACK)))
        self.end_headers()
        self.wfile.write(ACK)


def local_sample(count):
    """Loopback HTTPS, local trust anchor, original hostname verification."""
    net.reset_cancellation()
    with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
        conf = Path(tmp, "test.conf")
        conf.write_text(
            "[req]\nprompt=no\ndistinguished_name=name\nx509_extensions=test\n"
            f"[name]\nCN={HOST}\n[test]\nsubjectAltName=DNS:{HOST}\n"
        )
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-keyout",
                "key.pem",
                "-out",
                "cert.pem",
                "-config",
                "test.conf",
            ],
            cwd=tmp,
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        server_cert = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_cert.load_cert_chain(Path(tmp, "cert.pem"), Path(tmp, "key.pem"))
        server = stack.enter_context(
            http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Echo)
        )
        server.socket = server_cert.wrap_socket(server.socket, server_side=True)
        server.requests = 0
        worker = threading.Thread(
            target=server.serve_forever, args=(0.02,), daemon=True
        )
        worker.start()
        stack.callback(worker.join, 2)
        stack.callback(server.shutdown)
        opened = []

        connect = socket.socket.connect

        def local_tcp(sock, address):
            if address != (IP, 443):
                raise AssertionError("unexpected endpoint")
            opened.append(1)
            return connect(sock, server.server_address)

        default_context = ssl.create_default_context
        stack.enter_context(patch.object(transport, "NETWORK_DNS", "system"))
        stack.enter_context(patch.object(transport, "_resolve_public", return_value=IP))
        stack.enter_context(patch.object(socket.socket, "connect", local_tcp))
        stack.enter_context(
            patch.object(
                net.ssl,
                "create_default_context",
                side_effect=lambda: default_context(cafile=str(Path(tmp, "cert.pem"))),
            )
        )
        client = transport.IlinkClient()
        stack.callback(client.cancel)
        durations = []
        for i in range(count):
            start = time.perf_counter()
            if (
                client.send(ACCOUNT, dict(REPLY, client_id=str(i)))["message_id"]
                != "ack"
            ):
                raise AssertionError("missing simulated ACK")
            durations.append((time.perf_counter() - start) * 1000)
        return dict(
            requests=server.requests,
            tls_connections=len(opened),
            median_ms=round(statistics.median(durations), 3),
            total_ms=round(sum(durations), 3),
        )


class LocalTLS(unittest.TestCase):
    @unittest.skipUnless(shutil.which("openssl"), "test certificate tool unavailable")
    def test_real_loopback_tls_is_reused(self):
        result = local_sample(5)
        self.assertEqual(result["requests"], 5)
        self.assertLess(result["tls_connections"], result["requests"])


if __name__ == "__main__":
    if sys.argv[1:] == ["--benchmark"]:
        print(json.dumps(local_sample(50)))
    else:
        unittest.main()
