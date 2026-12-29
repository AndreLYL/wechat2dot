"""Bounded HTTPS on HTTPCore, with private routing supplied by each caller.

HTTPCore owns HTTP framing, CONNECT and response parsing. The network backend
only adds public-address pinning, original TLS identity and interruptible total
deadlines, which its default backend does not provide. Nothing is retried.
"""

from dataclasses import dataclass
import ipaddress
import json
import logging
import queue
import re
import select
import socket
import ssl
import threading
import time
from urllib.parse import urlencode

import httpcore


class NetworkFailure(Exception):
    """Only fixed categories cross this transport boundary."""

    def __init__(self, category, *, phase=None):
        self.category = category
        # Private fixed stages let a caller distinguish an idle poll deadline
        # from DNS, connection or TLS failure without exposing network detail.
        self.phase = phase
        super().__init__(category)


class NetworkAbort(NetworkFailure):
    def __init__(self):
        super().__init__("cancelled")


_active_lock = threading.Lock()
_active_requests = set()
_idle_clients = set()
_cancellation = threading.Event()
DNS_SLOTS = threading.BoundedSemaphore(4)
DNS_TIMEOUT = 10.0
MAX_DNS_RESPONSE = 32768


def cancellation_token():
    with _active_lock:
        return _cancellation


def cancel_all():
    """Stop this runtime's exchanges, including requests after a DNS deadline."""
    with _active_lock:
        _cancellation.set()
        requests = list(_active_requests)
        idle = list(_idle_clients)
    for client in idle:
        client.close()
    for active in requests:
        if not active._presence_cleanup:
            active.cancel()


def reset_cancellation():
    """Begin a new local runtime after its previous workers have fully stopped."""
    global _cancellation
    with _active_lock:
        if _active_requests:
            raise NetworkAbort()
        _cancellation = threading.Event()


def wait_for_retry(seconds, token):
    if token.wait(seconds):
        raise NetworkAbort()


def proxy_port(proxy):
    if proxy is None:
        return None
    match = re.fullmatch(r"http://127\.0\.0\.1:([0-9]{1,5})", proxy) if isinstance(proxy, str) else None
    if not match or not 1 <= int(match[1]) <= 65535:
        raise NetworkFailure("proxy_invalid")
    return int(match[1])


def public_ip(value):
    try:
        address = ipaddress.ip_address(value)
    except (ValueError, TypeError):
        raise NetworkFailure("dns_blocked") from None
    if (not address.is_global or address.is_multicast or address.is_reserved or address.is_unspecified
            or (address.version == 6 and (address.ipv4_mapped is not None or address.is_site_local
                                         or address.sixtofour is not None or address.teredo is not None))):
        raise NetworkFailure("dns_blocked")
    return address


def checked_addresses(entries):
    try:
        if not isinstance(entries, (list, tuple)) or not 0 < len(entries) <= 16:
            raise NetworkFailure("dns_failed")
        result = []
        for family, kind, protocol, *tail in entries:
            endpoint = tail[-1]
            if family not in (socket.AF_INET, socket.AF_INET6) or kind != socket.SOCK_STREAM:
                raise NetworkFailure("dns_failed")
            ip = public_ip(endpoint[0])
            if (ip.version == 4) != (family == socket.AF_INET) or endpoint[1] != 443:
                raise NetworkFailure("dns_failed")
            # Discard resolver-provided flow/scope identifiers for global IPv6.
            address = (str(ip), 443) if ip.version == 4 else (str(ip), 443, 0, 0)
            item = (family, kind, socket.IPPROTO_TCP, address)
            if item not in result:
                result.append(item)
        return result
    except NetworkFailure:
        raise
    except (ValueError, TypeError, IndexError, OverflowError):
        raise NetworkFailure("dns_failed") from None


def resolve_public_addresses(host, timeout=DNS_TIMEOUT, slots=None):
    """Bound libc DNS calls without accumulating unlimited stuck resolver threads."""
    return _resolve_public_addresses(host, timeout, DNS_SLOTS if slots is None else slots, cancellation_token())


def resolve_addresses(host, *, dns="system", proxy=None, timeout=DNS_TIMEOUT, slots=None):
    addresses, _ = resolve_addresses_with_ttl(host, dns=dns, proxy=proxy, timeout=timeout, slots=slots)
    return addresses


def resolve_addresses_with_ttl(host, *, dns="system", proxy=None, timeout=DNS_TIMEOUT, slots=None):
    """Return validated endpoints and the shortest advertised TTL in seconds.

    Google DoH uses a fixed public provider address and provider TLS identity.
    Its answer only supplies numeric endpoints: aliases never become new DNS
    requests, and every application exchange still verifies the original host.
    """
    proxy_port(proxy)
    if dns == "system":
        return resolve_public_addresses(host, timeout, slots), 0
    if dns != "google":
        raise NetworkFailure("dns_invalid")
    if (not isinstance(host, str) or not host or len(host) > 253
            or any(ord(character) <= 32 or character in "/\\?#@" for character in host)):
        raise NetworkFailure("dns_failed")
    addresses = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, ("8.8.8.8", 443))]
    try:
        response = request("dns.google", addresses, "GET",
                           "/resolve?" + urlencode({"name": host, "type": "A"}), None,
                           {"Accept": "application/dns-json"}, timeout=timeout,
                           max_response=MAX_DNS_RESPONSE, proxy=proxy, body_statuses={200})
    except NetworkFailure as error:
        # A provider answer limit is unrelated to the caller's media size cap.
        if error.category == "response_too_large":
            raise NetworkFailure("dns_response_too_large") from None
        raise
    if 300 <= response.status < 400:
        raise NetworkFailure("redirect")
    if response.status != 200:
        raise NetworkFailure("dns_failed")
    try:
        value = json.loads(response.body)
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise NetworkFailure("dns_failed") from None
    if (not isinstance(value, dict) or type(value.get("Status")) is not int or value["Status"] != 0
            or value.get("TC") is True or not isinstance(value.get("Answer"), list)
            or not 1 <= len(value["Answer"]) <= 16):
        raise NetworkFailure("dns_failed")
    result = []
    ttls = []
    for record in value["Answer"]:
        if (not isinstance(record, dict) or type(record.get("type")) is not int
                or record["type"] not in (1, 5) or not isinstance(record.get("data"), str)):
            raise NetworkFailure("dns_failed")
        ttl = record.get("TTL")
        ttls.append(ttl if type(ttl) is int and 0 <= ttl <= 0x7fffffff else 0)
        if record["type"] == 5:
            if (not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}\.?", record["data"])
                    or ".." in record["data"]):
                raise NetworkFailure("dns_failed")
            continue
        address = public_ip(record["data"])
        if address.version != 4:
            raise NetworkFailure("dns_failed")
        entry = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, (str(address), 443))
        if entry not in result:
            result.append(entry)
    if not result:
        raise NetworkFailure("dns_failed")
    return result, min(ttls)


def _resolve_public_addresses(host, timeout, slots, token, *, deadline=None):
    """The private resolver also serves the restricted presence-stop cleanup."""
    if token.is_set():
        raise NetworkAbort()
    deadline = time.monotonic() + timeout if deadline is None else deadline
    if time.monotonic() >= deadline:
        raise NetworkFailure("timeout")
    if not slots.acquire(blocking=False):
        raise NetworkFailure("dns_failed")
    resolved = queue.Queue(maxsize=1)

    def resolve():
        try:
            entries = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
            resolved.put((True, entries))
        except socket.gaierror as error:
            resolved.put((False, "dns_temporary" if error.errno == socket.EAI_AGAIN else "dns_failed"))
        except Exception:
            resolved.put((False, "dns_failed"))
        finally:
            slots.release()

    try:
        threading.Thread(target=resolve, name="bridge-dns", daemon=True).start()
    except (RuntimeError, OSError):
        slots.release()
        raise NetworkFailure("dns_failed") from None
    while True:
        if token.is_set():
            raise NetworkAbort()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise NetworkFailure("timeout")
        try:
            ok, entries = resolved.get(timeout=min(0.1, remaining))
            break
        except queue.Empty:
            continue
    if token.is_set():
        raise NetworkAbort()
    if time.monotonic() >= deadline:
        raise NetworkFailure("timeout")
    if not ok:
        raise NetworkFailure(entries)
    return checked_addresses(entries)


_private_request = threading.local()


class _NoPrivateTrace(logging.Filter):
    def filter(self, record):
        # HTTPCore DEBUG traces include response headers. Suppress them only for
        # this bridge's private exchanges, including library exception details.
        return not getattr(_private_request, "active", False)


for _logger_name in ("httpcore.connection", "httpcore.http11", "httpcore.proxy"):
    logging.getLogger(_logger_name).addFilter(_NoPrivateTrace())


class _DeadlineStream(httpcore.NetworkStream):
    def __init__(self, sock, backend):
        self.sock, self.backend = sock, backend

    def read(self, max_bytes, timeout=None):
        self.backend.phase = "response_read" if self.backend.request_written else "request_write"
        self.sock.settimeout(self.backend.remaining(timeout))
        chunk = self.sock.recv(max_bytes)
        if self.backend.frame is not None:
            self.backend.frame.observe(chunk)
        return chunk

    def write(self, buffer, timeout=None):
        self.backend.phase = "request_write"
        self.sock.settimeout(self.backend.remaining(timeout))
        self.sock.sendall(buffer)

    def close(self):
        self.backend.release(self.sock)

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        self.backend.phase = "tls"
        # CONNECT bytes, if any, do not count as the application request.
        self.backend.request_written = False
        numeric = self.backend.addresses[0][3][0]
        if server_hostname not in (self.backend.hostname, numeric, "[" + numeric + "]"):
            raise NetworkFailure("tls")
        # HTTPProxy 1.0.9 ignores the sni_hostname extension after CONNECT.
        # The private backend restores the caller-authorized TLS identity.
        server_hostname = self.backend.hostname
        self.sock.settimeout(self.backend.remaining(timeout))
        try:
            tls = ssl_context.wrap_socket(self.sock, server_hostname=server_hostname,
                                          do_handshake_on_connect=False)
        except BaseException:
            self.close()
            raise
        # Publish before handshake. Cancellation in wrap_socket's descriptor
        # detach window is detected at registration and closes the new socket.
        self.backend.replace(self.sock, tls)
        stream = _DeadlineStream(tls, self.backend)
        try:
            tls.settimeout(self.backend.remaining(timeout))
            tls.do_handshake()
            self.backend.remaining(timeout)
            return stream
        except BaseException:
            stream.close()
            raise

    def get_extra_info(self, info):
        if info == "ssl_object":
            return getattr(self.sock, "_sslobj", None)
        if info == "socket":
            return self.sock
        if info == "is_readable":
            # A FIN, buffered TLS data, or an uncheckable descriptor makes
            # an idle connection unusable. Never probe by writing a request.
            try:
                return bool(self.sock.pending() or select.select([self.sock], [], [], 0)[0])
            except (AttributeError, OSError, ValueError, TypeError):
                return True
        return None


class _PinnedBackend(httpcore.NetworkBackend):
    def __init__(self, hostname, addresses, proxy, timeout):
        self.hostname, self.addresses = hostname, checked_addresses(addresses)
        self.proxy_port = proxy_port(proxy)
        self.created = time.monotonic()
        self.deadline = self.created + timeout
        self.frame = None
        self.reused = False
        self.expired = threading.Event()
        self.cancelled = threading.Event()
        self.lock = threading.Lock()
        self.sockets = set()
        self.phase = "connect"
        self.request_written = False

    def remaining(self, timeout=None):
        if self.cancelled.is_set():
            raise NetworkAbort()
        remaining = self.deadline - time.monotonic()
        if self.expired.is_set() or remaining <= 0:
            raise TimeoutError()
        return remaining if timeout is None else min(remaining, timeout)

    def register(self, sock):
        with self.lock:
            self.sockets.add(sock)
        if self.expired.is_set() or time.monotonic() >= self.deadline:
            self.release(sock)
            raise TimeoutError()

    def replace(self, raw, tls):
        with self.lock:
            self.sockets.discard(raw)
            self.sockets.add(tls)
        if self.expired.is_set() or time.monotonic() >= self.deadline:
            self.release(tls)
            raise TimeoutError()

    def release(self, sock):
        with self.lock:
            self.sockets.discard(sock)
        try:
            sock.close()
        except OSError:
            pass

    def abort(self, cancelled=False):
        if cancelled:
            self.cancelled.set()
        self.expired.set()
        with self.lock:
            sockets = list(self.sockets)
        for sock in sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self.release(sock)

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.phase = "connect"
        self.reused = False
        if self.proxy_port is not None:
            if host != "127.0.0.1" or port != self.proxy_port:
                raise NetworkFailure("network")
            addresses = [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, (host, port))]
        else:
            if host != self.addresses[0][3][0] or port != 443:
                raise NetworkFailure("network")
            addresses = self.addresses
        # Address fallback only occurs inside connect_tcp before any HTTP bytes.
        # Neither a TLS failure nor a completed CONNECT/application write retries.
        for family, kind, protocol, address in addresses:
            raw = socket.socket(family, kind, protocol)
            self.register(raw)
            try:
                raw.settimeout(self.remaining(timeout))
                raw.connect(address)
                # Match HTTPCore's default TCP backend. Headers and a small
                # request body can arrive in separate writes; avoid waiting
                # for a delayed ACK before transmitting the second one.
                try:
                    raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except (AttributeError, OSError):
                    pass
                self.remaining(timeout)
                return _DeadlineStream(raw, self)
            except TimeoutError:
                self.release(raw)
                raise
            except OSError:
                self.release(raw)
        raise NetworkFailure("network", phase="connect")


@dataclass(frozen=True, repr=False)
class NetworkResponse:
    status: int
    body: bytes
    headers: tuple

    def header(self, name):
        target = name.lower().encode("ascii")
        for key, value in self.headers:
            if key.lower() == target:
                return value.decode("latin-1")
        return None


class _ResponseBoundary:
    """Additional keep-alive eligibility check; HTTPCore still parses HTTP.

    A second unsolicited response could already be in the HTTP parser's
    buffer, invisible to socket readiness probes. Pool only plain, completely
    consumed, length-delimited responses with no surplus bytes. Retain at
    most three bytes while looking for the header terminator.
    """

    def __init__(self):
        self.tail = b""
        self.size = None

    def observe(self, chunk):
        if self.size is not None:
            self.size += len(chunk)
            return
        block = self.tail + chunk
        end = block.find(b"\r\n\r\n")
        if end == -1:
            self.tail = block[-3:]
        else:
            self.tail = b""
            self.size = len(block) - end - 4

    def complete(self, response):
        lengths = []
        for name, value in response.headers:
            if name.lower() == b"content-length":
                lengths.append(value)
            if name.lower() == b"transfer-encoding":
                return False
        return (response.status == 200 and self.size == len(response.body)
                and lengths == [str(self.size).encode("ascii")])


@dataclass(frozen=True, repr=False)
class _IdleEntry:
    key: tuple
    backend: _PinnedBackend
    pool: httpcore.ConnectionPool
    until: float
    timer: threading.Timer


class IdleHTTPS:
    """A single unshared idle connection for one client's short POSTs.

    A checkout never queues. Simultaneous requests use distinct pools, each
    with its own deadline and cancellation owner. The last returned idle
    connection replaces the previous one. No request or header is cached.
    """

    IDLE_SECONDS = 4.0
    MAX_AGE = 30.0

    def __init__(self):
        self._entry = None
        self._generation = 0

    def _pop(self):
        entry, self._entry = self._entry, None
        _idle_clients.discard(self)
        if entry:
            entry.timer.cancel()
        return entry

    def close(self):
        with _active_lock:
            self._generation += 1
            entry = self._pop()
        if entry:
            entry.pool.close()

    def _expire(self, timer):
        with _active_lock:
            if not self._entry or self._entry.timer is not timer:
                return
            entry = self._pop()
        entry.pool.close()

    def take(self, key):
        with _active_lock:
            generation, entry = self._generation, self._pop()
        if entry:
            if entry.key == key and time.monotonic() < entry.until:
                return generation, entry.backend, entry.pool
            entry.pool.close()
        return generation, None, None

    def put(self, key, generation, backend, pool, token):
        now = time.monotonic()
        until = min(now + self.IDLE_SECONDS, backend.created + self.MAX_AGE)
        if now >= until:
            return False
        timer = threading.Timer(until - now, lambda: self._expire(timer))
        timer.daemon = True
        with _active_lock:
            if generation != self._generation or token is not _cancellation or token.is_set():
                return False
            # A failed cleanup timer must not turn a successful send into
            # an uncertain result. The caller closes the socket instead.
            try:
                timer.start()
            except (OSError, RuntimeError):
                return False
            previous = self._pop()
            self._entry = _IdleEntry(key, backend, pool, until, timer)
            _idle_clients.add(self)
        if previous:
            previous.pool.close()
        return True


class PinnedRequest:
    """One cancellable, bounded exchange; created after caller authorization/DNS."""

    def __init__(self, hostname, addresses, timeout, proxy=None, *, idle=None, scope=None):
        self.backend = _PinnedBackend(hostname, addresses, proxy, timeout)
        self.timeout, self.hostname, self.proxy = timeout, hostname, proxy
        self.cancellation = cancellation_token()
        self._presence_cleanup = False
        self._lease_lock = threading.Lock()
        self._retired = False
        self._started = False
        self.reused = False
        self._pool = None
        self._idle = idle if proxy is None and scope is not None else None
        if self._idle is not None:
            self._key = (self.cancellation, hostname, tuple(self.backend.addresses), scope)
            self._generation, previous, self._pool = idle.take(self._key)
            if previous is not None:
                previous.deadline = self.backend.deadline
                previous.phase = "connect"
                previous.request_written = False
                # If HTTPCore finds a readable/closed stream before writing,
                # a fresh connect resets this flag. Count actual reuse only.
                previous.reused = True
                self.backend = previous
            self.backend.frame = _ResponseBoundary()

    def _abort(self, cancelled=False):
        # A previous timer/cancel_all snapshot must never abort a new lease.
        with self._lease_lock:
            if not self._retired:
                self.backend.abort(cancelled=cancelled)

    def cancel(self):
        self._abort(cancelled=True)

    def execute(self, method, target, body, headers, max_response, body_statuses=None):
        with self._lease_lock:
            if self._started:
                raise NetworkFailure("network")
            self._started = True

        def trace(event, _info):
            # HTTPCore can read a response after suppressing a partial write
            # error. Only its complete-body event proves the request was sent.
            if event == "http11.send_request_body.complete":
                self.backend.request_written = True

        timer = threading.Timer(self.timeout, self._abort)
        timer.daemon = True
        pool, self._pool, reusable = self._pool, None, False
        previous = getattr(_private_request, "active", False)
        _private_request.active = True
        with _active_lock:
            _active_requests.add(self)
        try:
            try:
                timer.start()
            except (OSError, RuntimeError):
                raise NetworkFailure("network", phase="connect") from None
            if self.cancellation.is_set():
                raise NetworkAbort()
            self.backend.remaining()
            numeric = self.backend.addresses[0][3][0]
            # HTTPCore builds CONNECT from the origin; IPv6 needs brackets.
            wire_host = "[" + numeric + "]" if ":" in numeric and self.proxy else numeric
            url = httpcore.URL(scheme=b"https", host=wire_host.encode("ascii"), port=443,
                               target=target.encode("ascii"))
            request_headers = {key: value for key, value in headers.items() if key.lower() != "host"}
            request_headers["Host"] = self.hostname
            request_headers["Accept-Encoding"] = "identity"
            if pool is None:
                kwargs = {"ssl_context": ssl.create_default_context(), "network_backend": self.backend,
                          "max_connections": 1, "max_keepalive_connections": int(self._idle is not None),
                          "http2": False, "retries": 0}
                pool = httpcore.HTTPProxy(self.proxy, **kwargs) if self.proxy else httpcore.ConnectionPool(**kwargs)
            with pool.stream(method, url, headers=request_headers, content=body,
                                   extensions={"sni_hostname": self.hostname,
                                               "trace": trace,
                                               "timeout": {key: self.timeout for key in ("connect", "read", "write", "pool")}}) as response:
                if response.status != 200:
                    # A known rejection is not an idle getupdates deadline.
                    self.backend.phase = "response_error"
                data = bytearray()
                if body_statuses is None or response.status in body_statuses:
                    for key, value in response.headers:
                        if key.lower() == b"content-length" and (not value.isdigit() or int(value) > max_response):
                            raise NetworkFailure("response_too_large")
                    for chunk in response.iter_stream():
                        self.backend.remaining()
                        if len(data) + len(chunk) > max_response:
                            raise NetworkFailure("response_too_large")
                        data.extend(chunk)
                self.backend.remaining()
                result = NetworkResponse(response.status, bytes(data), tuple(response.headers))
            self.reused = self.backend.reused
            reusable = (self._idle is not None and self.backend.request_written
                        and self.backend.frame.complete(result))
            return result
        except NetworkFailure as error:
            if self.backend.cancelled.is_set() or self.cancellation.is_set():
                raise NetworkAbort() from None
            if error.category == "timeout" and error.phase is None:
                error.phase = self.backend.phase
            raise
        except (TimeoutError, httpcore.TimeoutException):
            if self.backend.cancelled.is_set() or self.cancellation.is_set():
                raise NetworkAbort() from None
            raise NetworkFailure("timeout", phase=self.backend.phase) from None
        except ssl.SSLCertVerificationError:
            if self.backend.cancelled.is_set() or self.cancellation.is_set():
                raise NetworkAbort() from None
            raise NetworkFailure("timeout" if self.backend.expired.is_set() else "tls",
                                 phase=self.backend.phase) from None
        except ssl.SSLError:
            if self.backend.cancelled.is_set() or self.cancellation.is_set():
                raise NetworkAbort() from None
            # An EOF/reset during TLS is a transport interruption, not proof
            # that the peer certificate is invalid. Callers may retry safely;
            # every new exchange still performs full hostname verification.
            raise NetworkFailure("timeout" if self.backend.expired.is_set() else "network",
                                 phase=self.backend.phase) from None
        except (httpcore.ProtocolError, httpcore.ProxyError, ValueError, TypeError, UnicodeError):
            if self.backend.cancelled.is_set() or self.cancellation.is_set():
                raise NetworkAbort() from None
            raise NetworkFailure("network", phase=self.backend.phase) from None
        except (OSError, httpcore.NetworkError):
            if self.backend.cancelled.is_set() or self.cancellation.is_set():
                raise NetworkAbort() from None
            raise NetworkFailure("timeout" if self.backend.expired.is_set() else "network",
                                 phase=self.backend.phase) from None
        finally:
            timer.cancel()
            with self._lease_lock:
                self._retired = True
            try:
                cached = (reusable and not self.backend.expired.is_set() and self.backend.sockets
                          and self._idle.put(self._key, self._generation, self.backend, pool, self.cancellation))
                if not cached:
                    if pool is not None:
                        pool.close()
                    with self.backend.lock:
                        sockets = list(self.backend.sockets)
                    for sock in sockets:
                        self.backend.release(sock)
            finally:
                _private_request.active = previous
                with _active_lock:
                    _active_requests.discard(self)


def request(hostname, addresses, method, target, body, headers, *, timeout,
            max_response, proxy=None, body_statuses=None):
    return PinnedRequest(hostname, addresses, timeout, proxy).execute(
        method, target, body, headers, max_response, body_statuses)


def presence_stop(hostname, body, headers, *, addresses=None):
    """Cancel typing for shutdown, even after ordinary network work was cancelled."""
    return _bounded_stop(hostname, body, headers, addresses, typing=True)


def lifecycle_stop(hostname, body, headers, *, addresses=None):
    return _bounded_stop(hostname, body, headers, addresses, typing=False)


def _bounded_stop(hostname, body, headers, addresses, *, typing):
    # Only these two fixed operations may outlive ordinary network cancellation.
    error = 'presence_stop_invalid' if typing else 'lifecycle_stop_invalid'
    if (not isinstance(hostname, str) or not hostname.endswith('.weixin.qq.com')
            or not re.fullmatch(r'[a-z0-9]+(?:[a-z0-9.-]*[a-z0-9])?', hostname)
            or '..' in hostname or not isinstance(body, bytes) or len(body) > 32768):
        raise NetworkFailure(error)
    try:
        value = json.loads(body)
        if not isinstance(value, dict):
            raise NetworkFailure(error)
        if typing:
            path = '/ilink/bot/sendtyping'
            if (set(value) != {'ilink_user_id', 'typing_ticket', 'status', 'base_info'}
                    or type(value['status']) is not int or value['status'] != 2
                    or not isinstance(value['ilink_user_id'], str) or not value['ilink_user_id']
                    or not isinstance(value['typing_ticket'], str) or not value['typing_ticket']):
                raise NetworkFailure(error)
        else:
            path = '/ilink/bot/msg/notifystop'
            if (set(value) != {'base_info'} or not isinstance(value['base_info'], dict)
                    or set(value['base_info']) != {'channel_version', 'bot_agent'}
                    or not all(isinstance(v, str) and 0 < len(v) <= 128 for v in value['base_info'].values())):
                raise NetworkFailure(error)
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise NetworkFailure(error) from None
    deadline = time.monotonic() + 3
    cleanup_signal = threading.Event()
    if addresses is None:
        addresses = _resolve_public_addresses(hostname, deadline - time.monotonic(), DNS_SLOTS,
                                             cleanup_signal, deadline=deadline)
    else:
        addresses = checked_addresses(addresses)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise NetworkFailure('timeout')
    exchange = PinnedRequest(hostname, addresses, remaining)
    # This private capability exists only after validating the fixed stop
    # operation. Neither request() nor IlinkClient._post accepts an override.
    exchange.cancellation = cleanup_signal
    exchange._presence_cleanup = True
    exchange.backend.deadline = deadline
    return exchange.execute('POST', path, body, headers, 1024 * 1024, {200})
