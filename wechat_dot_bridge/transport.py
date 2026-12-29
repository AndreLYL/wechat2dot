"""Private Weixin message and media transport; no model or agent backend."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import threading
import time
import tomllib
from urllib.parse import urlsplit

from .send_recovery import retry_delay
from .errors import BridgeError
from wechat2dot import DEFAULT_CHANNEL_VERSION, __version__
from .net_transport import DNS_SLOTS, IdleHTTPS, NetworkFailure, PinnedRequest, lifecycle_stop, presence_stop, resolve_addresses_with_ttl


DEFAULT_BASE_URL = "https://ilinkai.weixin.qq.com"
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_IMPORT_BYTES = 2 * 1024 * 1024
MAX_TEXT_BYTES = 8192
MAX_CONTEXT_BYTES = 16384
MAX_CURSOR_BYTES = 65536
DNS_TIMEOUT_SECONDS = 10.0
MAX_ILINK_DNS_TTL = 60
_SHORT_PATHS = ("/ilink/bot/getconfig", "/ilink/bot/sendtyping", "/ilink/bot/sendmessage")
_DNS_SLOTS = DNS_SLOTS
NETWORK_DNS = "system"
_ID = re.compile(r"[A-Za-z0-9@._-]{1,128}\Z")
_OWNER = re.compile(r"[A-Za-z0-9@._+-]{1,256}\Z")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _json_object(raw: bytes, error="response_invalid") -> dict:
    try:
        result = json.loads(raw, object_pairs_hook=_unique_object)
        if not isinstance(result, dict):
            raise ValueError("not an object")
        return result
    except (UnicodeError, ValueError, RecursionError):
        raise BridgeError(error) from None


def _endpoint(base_url: str) -> tuple[str, str]:
    """Only Tencent Weixin HTTPS origins are usable, including imported origins."""
    try:
        if not isinstance(base_url, str) or any(c.isspace() for c in base_url):
            raise ValueError("invalid URL")
        parsed = urlsplit(base_url)
        host = parsed.hostname
        if (
            parsed.scheme != "https"
            or not host
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
            or parsed.query
            or parsed.fragment
            or parsed.path not in ("", "/")
            or not host.isascii()
            or not host.endswith(".weixin.qq.com")
            or "\\" in base_url
        ):
            raise ValueError("disallowed URL")
        # Empty DNS labels, percent escapes and trailing dots are unnecessary here.
        if not re.fullmatch(r"[a-z0-9]+(?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9]+(?:[a-z0-9-]*[a-z0-9])?)+", host):
            raise ValueError("invalid hostname")
        return host, f"https://{host}"
    except (ValueError, TypeError):
        raise BridgeError("endpoint_rejected") from None


def configure_network(dns="system"):
    if dns not in ("system", "google"):
        raise BridgeError("config_invalid")
    global NETWORK_DNS
    NETWORK_DNS = dns


class TransientPreSendError(BridgeError):
    """The transport failed transiently before it could write an iLink request."""


def _resolve_endpoint(host, dns):
    try:
        addresses, ttl = resolve_addresses_with_ttl(host, dns=dns, timeout=DNS_TIMEOUT_SECONDS, slots=_DNS_SLOTS)
        return addresses[0][3][0], ttl
    except NetworkFailure as error:
        category = {"timeout": "network_timeout", "cancelled": "network_cancelled"}.get(error.category, "dns_rejected")
        if error.category in ("network", "timeout", "dns_temporary"):
            raise TransientPreSendError(category) from None
        raise BridgeError(category) from None


def _resolve_public(host: str) -> str:
    return _resolve_endpoint(host, NETWORK_DNS)[0]


def _pinned_address(address):
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, (address, 443))]


def _checked_string(value, maximum, error="binding_invalid") -> str:
    if not isinstance(value, str) or not value or len(value.encode("utf-8")) > maximum:
        raise BridgeError(error)
    return value


def _binding(binding: dict) -> dict:
    if not isinstance(binding, dict):
        raise BridgeError("binding_invalid")
    account = binding.get("id")
    owner = binding.get("owner")
    if not isinstance(account, str) or not _ID.fullmatch(account):
        raise BridgeError("binding_invalid")
    if not isinstance(owner, str) or not _OWNER.fullmatch(owner):
        raise BridgeError("binding_invalid")
    token = _checked_string(binding.get("token"), 8192).strip()
    if not token or not token.isascii() or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in token) or "${" in token:
        raise BridgeError("binding_invalid")
    _host, origin = _endpoint(binding.get("base_url", DEFAULT_BASE_URL))
    cursor = binding.get("cursor", "")
    if not isinstance(cursor, str) or len(cursor.encode("utf-8")) > MAX_CURSOR_BYTES:
        raise BridgeError("binding_invalid")
    return {"id": account, "owner": owner, "token": token, "base_url": origin, "cursor": cursor}


class IlinkClient:
    """Direct HTTPS client: no environment proxy, redirects, or response logging."""

    def __init__(self, clock=time.time, *, channel_version=DEFAULT_CHANNEL_VERSION):
        self.channel_version = channel_version
        self.clock = clock
        self.poll_timeout = 40.0
        self.connections = set()
        self.connection_lock = threading.Lock()
        self.resolved = {}
        self._dns_cache = None
        self._short_posts = IdleHTTPS()
        self._counts = dict(short_requests=0, short_reused=0, send_requests=0, send_reused=0)

    def connection_stats(self):
        """Completed short HTTP exchanges in this process, including HTTP rejections."""
        with self.connection_lock:
            return dict(self._counts)

    def _address(self, host):
        # libc owns caching for system DNS. It does not expose an answer TTL.
        if NETWORK_DNS != "google":
            return _resolve_public(host)
        with self.connection_lock:
            cached = self._dns_cache
            if cached and cached[0] == host and time.monotonic() < cached[2]:
                return cached[1]
        started = time.monotonic()
        address, ttl = _resolve_endpoint(host, "google")
        with self.connection_lock:
            # A slower concurrent lookup must not overwrite a newer answer.
            if self._dns_cache is cached:
                self._dns_cache = (host, address, started + min(ttl, MAX_ILINK_DNS_TTL))
        return address

    def _post_scope(self, path, binding, host, address):
        # Never pool a long poll, media transfer, lifecycle or shutdown request.
        if path not in _SHORT_PATHS:
            return None
        dns, expiry = NETWORK_DNS, None
        if dns == "google":
            with self.connection_lock:
                entry = self._dns_cache
            if not entry or entry[:2] != (host, address) or time.monotonic() >= entry[2]:
                return None
            expiry = entry[2]
        # No token material in the idle connection's identity. A rotation
        # or a changed binding always gets a freshly verified TLS session.
        auth = hashlib.sha256(binding["token"].encode("ascii")).digest()
        return binding["id"], binding["owner"], auth, dns, expiry

    def cancel(self):
        with self.connection_lock:
            connections = list(self.connections)
        self._short_posts.close()
        for connection in connections:
            connection.cancel()

    @staticmethod
    def _headers(binding):
        return {
            "Content-Type": "application/json",
            "AuthorizationType": "ilink_bot_token",
            "Authorization": "Bearer " + binding["token"],
            "X-WECHAT-UIN": base64.b64encode(str(secrets.randbits(32)).encode("ascii")).decode("ascii"),
            "iLink-App-Id": "bot",
            "iLink-App-ClientVersion": "256",
        }

    @staticmethod
    def _response(response, allow_empty=False, *, void_ack=False):
        if response.status in (401, 403):
            raise BridgeError("auth_required")
        if 300 <= response.status < 400:
            raise BridgeError("endpoint_rejected")
        if response.status == 429:
            raise BridgeError("rate_limited")
        if response.status != 200:
            raise BridgeError("http_error")
        if void_ack:
            # CC Connect client.go sendTyping and Tencent's wrapper use only
            # HTTP success; the bounded response body is an opaque ACK.
            return {}
        return {} if allow_empty and not response.body.strip() else _json_object(response.body)

    def _post(self, binding: dict, path: str, body: dict, timeout: float, allow_empty=False) -> dict:
        binding = _binding(binding)
        host, _origin = _endpoint(binding["base_url"])
        address = self._address(host)
        self.resolved[host] = address
        connection = None
        try:
            encoded = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            headers = self._headers(binding)
            scope = self._post_scope(path, binding, host, address)
            connection = PinnedRequest(host, _pinned_address(address), timeout,
                                       idle=self._short_posts, scope=scope)
            with self.connection_lock:
                self.connections.add(connection)
            response = connection.execute("POST", path, encoded, headers, MAX_RESPONSE_BYTES, {200})
            if path in _SHORT_PATHS:
                reused = int(getattr(connection, "reused", False) is True)
                with self.connection_lock:
                    self._counts["short_requests"] += 1
                    self._counts["short_reused"] += reused
                    if path == "/ilink/bot/sendmessage":
                        self._counts["send_requests"] += 1
                        self._counts["send_reused"] += reused
            if path == "/ilink/bot/sendmessage" and response.status == 429:
                error = BridgeError("http_rate_limited")
                error.retry_delay = retry_delay(response.header("retry-after"), self.clock())
                raise error
            try:
                return self._response(response, allow_empty, void_ack=path == "/ilink/bot/sendtyping")
            except BridgeError as error:
                if path == "/ilink/bot/sendmessage":
                    error.http_status = response.status
                raise
        except BridgeError:
            raise
        except NetworkFailure as error:
            category = {"timeout": "network_timeout", "response_too_large": "response_too_large", "cancelled": "network_cancelled"}.get(error.category, "network_error")
            if error.phase in ("connect", "tls"):
                with self.connection_lock:
                    if self._dns_cache and self._dns_cache[:2] == (host, address):
                        self._dns_cache = None
                if error.category in ("network", "timeout"):
                    raise TransientPreSendError(category) from None
            failure = BridgeError(category)
            failure._network_phase = error.phase
            raise failure from None
        except (ValueError, UnicodeError, RecursionError):
            raise BridgeError("network_error") from None
        finally:
            if connection is not None:
                with self.connection_lock:
                    self.connections.discard(connection)

    def _base_info(self) -> dict:
        return {"channel_version": self.channel_version, "bot_agent": f"wechat2dot/{__version__}"}

    def notify_lifecycle(self, binding, *, started):
        checked = _binding(binding)
        body = {"base_info": self._base_info()}
        if started:
            result = self._post(checked, "/ilink/bot/msg/notifystart", body, 3)
        else:
            host, _ = _endpoint(checked["base_url"])
            addresses = _pinned_address(self.resolved[host]) if NETWORK_DNS == "google" and host in self.resolved else None
            try:
                response = lifecycle_stop(host, json.dumps(body).encode(), self._headers(checked), addresses=addresses)
            except NetworkFailure:
                raise BridgeError("notify_stop_failed") from None
            result = self._response(response, allow_empty=True)
        error = _application_error(result)
        if error:
            raise BridgeError(error)

    def poll(self, binding: dict) -> dict:
        checked = _binding(binding)
        try:
            response = self._post(checked, "/ilink/bot/getupdates", {
                "get_updates_buf": checked["cursor"], "base_info": self._base_info(),
            }, self.poll_timeout)
        except BridgeError as error:
            # Only a deadline while reading the response to a written poll is
            # an empty round. Other failures retain diagnostics and backoff.
            if error.code != "network_timeout" or getattr(error, "_network_phase", None) != "response_read":
                raise
            return {"msgs": [], "get_updates_buf": checked["cursor"]}
        timeout = response.get("longpolling_timeout_ms")
        if type(timeout) is int and 0 < timeout <= 120000:
            self.poll_timeout = timeout / 1000 + 5
        return response

    def typing_ticket(self, binding, context_token):
        checked = _binding(binding)
        context = _checked_string(context_token, MAX_CONTEXT_BYTES, "context_required")
        result = self._post(checked, "/ilink/bot/getconfig", {
            "ilink_user_id": checked["owner"], "context_token": context,
            "base_info": self._base_info()}, 5.0)
        error = _application_error(result)
        if error:
            raise BridgeError(error)
        ticket = result.get("typing_ticket")
        return _checked_string(ticket, MAX_CONTEXT_BYTES, "typing_unavailable")

    def send_typing(self, binding, ticket, status):
        checked = _binding(binding)
        if type(status) is not int or status not in (1, 2):
            raise BridgeError("invalid_typing_status")
        ticket = _checked_string(ticket, MAX_CONTEXT_BYTES, "typing_unavailable")
        result = self._post(checked, "/ilink/bot/sendtyping", {
            "ilink_user_id": checked["owner"], "typing_ticket": ticket,
            "status": status, "base_info": self._base_info()}, 5.0, allow_empty=True)
        error = _application_error(result)
        if error:
            raise BridgeError(error)

    def stop_typing(self, binding, ticket):
        """Bounded shutdown cleanup; cannot start presence or send a message."""
        checked = _binding(binding)
        host, _ = _endpoint(checked['base_url'])
        ticket = _checked_string(ticket, MAX_CONTEXT_BYTES, "typing_unavailable")
        body = json.dumps({"ilink_user_id": checked['owner'], "typing_ticket": ticket,
                           "status": 2, "base_info": self._base_info()},
                          ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        try:
            # Reuse only a validated numeric endpoint from this client's own
            # request. Shutdown must not restart a cancelled DoH exchange.
            addresses = _pinned_address(self.resolved[host]) if NETWORK_DNS == "google" and host in self.resolved else None
            response = presence_stop(host, body, self._headers(checked), addresses=addresses)
            error = _application_error(self._response(response, void_ack=True))
            if error:
                raise BridgeError(error)
        except NetworkFailure as error:
            raise BridgeError('network_timeout' if error.category == 'timeout' else 'network_error') from None

    def send(self, binding: dict, reply: dict) -> dict:
        checked = _binding(binding)
        if not isinstance(reply, dict) or reply.get("peer") != checked["owner"]:
            raise BridgeError("invalid_reply")
        text = reply.get("text", "")
        attachment = reply.get("attachment")
        if text or attachment is None:
            text = _checked_string(text, MAX_TEXT_BYTES, "invalid_reply")
        items = [{"type": 1, "text_item": {"text": text}}] if text else []
        if attachment is not None:
            from .media import upload_item
            items.append(upload_item(self, checked, attachment))
        context = _checked_string(reply.get("context_token"), MAX_CONTEXT_BYTES, "context_required")
        client_id = _checked_string(reply.get("client_id"), 256, "invalid_reply")
        return self._post(checked, "/ilink/bot/sendmessage", {
            "msg": {
                "from_user_id": "", "to_user_id": checked["owner"],
                "client_id": client_id, "message_type": 2, "message_state": 2,
                "context_token": context,
                "item_list": items,
            }, "base_info": self._base_info(),
        }, 15.0, allow_empty=True)


def _application_error(response: dict, *, sendmessage=False) -> str | None:
    if not isinstance(response, dict):
        return "response_invalid"
    known_fields = {"upload_full_url", "upload_param", "typing_ticket", "ret", "errcode", "errmsg", "message_id", "msgs", "get_updates_buf", "longpolling_timeout_ms"}
    if response and not known_fields.intersection(response):
        return "response_invalid"
    codes = []
    for name in ("ret", "errcode"):
        if name not in response:
            continue
        value = response[name]
        if value is None:
            continue
        if not isinstance(value, int) or isinstance(value, bool):
            return "response_invalid"
        codes.append(value)
    if -14 in codes:
        return "auth_required"
    if sendmessage and any(code != 0 for code in codes):
        # A contradictory success identifier makes a replay unsafe.
        if response.get("message_id"):
            return "response_invalid"
        if response.get("ret") == -2 or (
                response.get("errcode") == -2 and "prepare failed" in str(response.get("errmsg", "")).lower()):
            return "possible_context_expired"
    if not sendmessage and -2 in codes and "prepare failed" in str(response.get("errmsg", "")).lower():
        return "rate_limited"
    if any(code != 0 for code in codes):
        # No inferred undocumented error-code mapping. A named context-token
        # rejection can be classified without retaining the remote error text.
        message = response.get("errmsg", "")
        if isinstance(message, str) and any(x in message.lower() for x in ("context_token", "context token", "上下文")):
            return "context_required"
        return "gateway_error"
    return None


def _numeric_identifier(value) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value) if 0 <= value < 2 ** 64 else None
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value):
        integer = int(value)
        return str(integer) if integer < 2 ** 64 else None
    return None


def _compact_reference(ref):
    from .media import KINDS, safe_name
    from .message_format import (
        compact_attachment_quote,
        compact_quote_text,
        partial_quote,
        reference_id,
    )

    item = ref.get("message_item")
    item = item if isinstance(item, dict) else {}
    item_type = item.get("type")
    kind = KINDS.get(item_type) if type(item_type) is int else None
    ids = list(dict.fromkeys(filter(None, (
        reference_id(ref.get("svr_id")), reference_id(item.get("msg_id"))
    ))))
    partial = ref.get("partial_text")
    selected = False
    if kind:
        body = item.get(kind + "_item")
        filename = body.get("file_name") if isinstance(body, dict) else None
        preview = compact_attachment_quote(
            kind, safe_name(filename) if isinstance(filename, str) and filename else None
        )
        partial = None
    else:
        body = item.get("text_item")
        original = body.get("text") if isinstance(body, dict) else None
        if isinstance(original, str):
            original = original.encode("utf-8", errors="replace").decode("utf-8")
            excerpt = partial_quote(original, partial)
            selected = excerpt != original
            preview = compact_quote_text(excerpt)
        else:
            preview = ""
        if not preview:
            preview = compact_quote_text(ref.get("title"))
    return {"ids": ids, "preview": preview, "partial": partial, "selected": selected}


def _normalize_message(
    message: dict, binding: dict, now: float, *, native_messages=False
) -> dict | None:
    if not isinstance(message, dict):
        return None
    if (message.get("from_user_id") != binding["owner"] or message.get("group_id")
            or message.get("room_id") or message.get("delete_time_ms")):
        return None
    accounts = {binding["id"]}
    if binding["id"].endswith("-im-bot"):
        accounts.add(binding["id"][:-7] + "@im.bot")
    elif binding["id"].endswith("@im.bot"):
        accounts.add(binding["id"][:-7] + "-im-bot")
    if "to_user_id" in message and (not isinstance(message["to_user_id"], str) or message["to_user_id"] not in accounts):
        return None
    if type(message.get("message_type")) is not int or message["message_type"] != 1:
        return None
    if type(message.get("message_state")) is not int or message["message_state"] != 2:
        return None
    items = message.get("item_list")
    if not isinstance(items, list) or not items or len(items) > 32:
        return None
    parts, attachments, quotes = [], [], []
    from .media import descriptor, KINDS
    for item in items:
        if not isinstance(item, dict) or type(item.get("type")) is not int:
            return None
        ref = item.get("ref_msg")
        if native_messages and isinstance(ref, dict) and ref:
            quotes.append(_compact_reference(ref))
        if ref and not native_messages:
            from .message_format import quote_content
            quoted, quoted_media = quote_content(ref)
            if quoted_media:
                quoted_body=quoted_media.get(KINDS[quoted_media["type"]]+"_item")
                if not isinstance(quoted_body,dict) or not isinstance(quoted_body.get("media"),dict):
                    quoted_media=None
            if isinstance(ref, dict):
                from .message_format import reference_id
                nested=ref.get("message_item")
                rid=reference_id(ref.get("svr_id")) or reference_id(nested.get("msg_id") if isinstance(nested,dict) else None)
                inline=bool(quoted_media or (quoted and quoted!="[引用内容暂不可用]"))
                quotes.append({"source_id":rid,"partial":ref.get("partial_text"),"inline":inline,
                    "shape":{"reference_fields":[k for k in ref if re.fullmatch(r"[a-zA-Z_]{1,64}",k)][:32],
                             "item_fields":[k for k in nested if re.fullmatch(r"[a-zA-Z_]{1,64}",k)][:32] if isinstance(nested,dict) else []}})
                if rid and quoted=="[引用内容暂不可用]":
                    quoted=""
            if quoted:
                parts.append("[引用]\n" + quoted + "\n[/引用]")
            if quoted_media:
                try:
                    attachments.append(descriptor(quoted_media))
                except BridgeError as error:
                    attachments.append({"kind": KINDS[quoted_media["type"]], "name": "quoted", "error": error.code})
        if item["type"] == 1:
            text_item = item.get("text_item")
            if text_item is None:
                # CC parse.go:24 also skips a nil TextItem. Quote handling
                # above has already retained any reference on this placeholder.
                continue
            if not isinstance(text_item, dict):
                return None
            # text,omitempty in CC's typed protocol permits an empty object
            # placeholder before voice/media. Explicit wrong types stay invalid.
            text = text_item.get("text", "")
            if not isinstance(text, str):
                return None
            parts.append(text)
        elif item["type"] in KINDS:
            if item["type"] == 3 and isinstance(item.get("voice_item"), dict) and isinstance(item["voice_item"].get("text"), str) and item["voice_item"]["text"].strip():
                parts.append(item["voice_item"]["text"])
                if not isinstance(item["voice_item"].get("media"), dict):
                    continue
            if item["type"] in KINDS:
                try:
                    attachments.append(descriptor(item))
                except BridgeError as error:
                    attachments.append({"kind": KINDS[item["type"]], "name": KINDS[item["type"]], "error": error.code})
        else:
            # Preserve readable content when future protocol items accompany it.
            parts.append("[暂不支持的微信内容类型：" + str(item["type"]) + "]")
    from .attachment_store import media_identity
    unique_attachments,seen_media=[],set()
    for attachment in attachments:
        identity=media_identity(attachment)
        if identity is not None:
            if identity in seen_media:continue
            seen_media.add(identity)
        unique_attachments.append(attachment)
    attachments=unique_attachments
    if len(attachments) > 8:
        attachments = [{"kind": "file", "name": "attachments", "error": "media_too_large"}]
    text = "\n".join(parts)
    if not text.strip():
        if native_messages and (quotes or any(ref["kind"] != "voice" for ref in attachments)):
            text = ""
        elif attachments:
            text = "[微信附件]"
        else:
            return None
    try:
        if len(text.encode("utf-8")) > MAX_TEXT_BYTES:
            return None
    except UnicodeError:
        return None
    identifier = _numeric_identifier(message.get("message_id"))
    if identifier is None and isinstance(message.get("message_id"), str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}",message["message_id"]) and not message["message_id"].isdigit():
        identifier = message["message_id"]
    if identifier == "0":
        identifier = None
    if identifier is None:
        for item in items:
            item_id = item.get("msg_id")
            if isinstance(item_id, str) and item_id.strip() and len(item_id) <= 256:
                identifier = "item:" + item_id.strip()
                break
    if identifier is not None:
        source_id = "message:" + identifier
    else:
        client_id = message.get("client_id")
        if not isinstance(client_id, str) or not client_id or len(client_id) > 256:
            client_id = None
        seq = _numeric_identifier(message.get("seq"))
        if client_id is None and seq is None:
            return None
        timestamp = message.get("create_time_ms")
        if type(timestamp) not in (int, float) or not math.isfinite(timestamp):
            timestamp = None
        identity = json.dumps([binding["id"], binding["owner"], client_id, seq, timestamp], separators=(",", ":"), ensure_ascii=True)
        source_id = "fallback:" + hashlib.sha256(identity.encode("ascii")).hexdigest()
    created = message.get("create_time_ms")
    # CC treats a zero/missing create_time_ms as unknown. Known protocol times
    # are milliseconds; the private Store value is always seconds.
    if type(created) not in (int, float) or not math.isfinite(created) or created <= 0:
        created_at = now
    else:
        created_at = created / 1000.0
    context = message.get("context_token", "")
    try:
        if not isinstance(context, str) or len(context.encode("utf-8")) > MAX_CONTEXT_BYTES:
            return None
    except UnicodeError:
        return None
    from .message_format import reference_id
    aliases=list(dict.fromkeys(r for value in [message.get("message_id"), *(item.get("msg_id") for item in items)] if (r:=reference_id(value))))
    # Only an explicit owner text may select the official loopback. A
    # transcript or quoted message can normalize to exactly the same string.
    probe = (not native_messages and text == "/w2d-speed" and len(items) == 1
             and items[0]["type"] == 1 and "ref_msg" not in items[0] and "ref_msg" not in message
             and set(items[0]["text_item"]) == {"text"} and "media" not in items[0]
             and not any(not isinstance(k, str) or k.endswith("_item") and k != "text_item" for k in items[0])
             and not attachments and not quotes)
    return {**({"local_speed_probe": True} if probe else {}),
            "aliases":aliases,"source_id": source_id, "peer": binding["owner"], "text": text,
            "created_at": created_at, "context_token": context or None, "attachments": attachments, "quotes": quotes}


class WeixinWorker:
    def __init__(self, store, client=None, *, on_received=None):
        self.store = store
        self.client = client if client is not None else IlinkClient()
        self.send_after = 0
        self.on_received = on_received
        self.poll_added = 0

    def _record_error(self, code: str, stale=False):
        self.store.record_error(code)
        if code == "auth_required":
            self.store.set_enabled(False)
            if stale and hasattr(self.store, "pause_session"):
                self.store.pause_session()
        elif code == "rate_limited":
            self.send_after = time.monotonic() + 30

    def poll_once(self) -> bool:
        self.poll_added = 0
        if hasattr(self.store,"resume_session"):
            self.store.resume_session()
        binding = self.store.get_binding()
        if not binding or not binding.get("enabled"):
            return False
        try:
            response = self.client.poll(binding)
            received_at=getattr(self.client,"clock",time.time)()
            error = _application_error(response)
            if error:
                self._record_error(error, stale=response.get("ret") == -14 or response.get("errcode") == -14)
                return False
            messages = response.get("msgs", [])
            cursor = response.get("get_updates_buf", binding.get("cursor", ""))
            if not isinstance(messages, list) or len(messages) > 1000:
                raise BridgeError("response_invalid")
            if not isinstance(cursor, str) or len(cursor.encode("utf-8")) > MAX_CURSOR_BYTES:
                raise BridgeError("response_invalid")
            clock = getattr(self.client, "clock", time.time)
            native = getattr(self.store, "native_messages", False) is True
            if native and hasattr(self.store, "observe_echoes"):
                self.store.observe_echoes(binding, messages)
            normalized = [
                item
                for message in messages
                if (item := _normalize_message(message, binding, clock(), native_messages=native)) is not None
            ]
            for item in normalized:
                item["received_at"]=received_at
            # Store commits messages, owner context and cursor as one transaction.
            options = {"after_commit": self.on_received} if self.on_received is not None else {}
            self.poll_added = self.store.ingest(binding["id"], normalized, cursor or binding.get("cursor", ""), **options)
            self.store.record_error(None)
            return True
        except BridgeError as error:
            self._record_error(error.code)
            return False
        except (UnicodeError, ValueError, TypeError, OverflowError):
            self._record_error("response_invalid")
            return False

    def send_once(self) -> bool:
        if time.monotonic() < self.send_after:
            return False
        binding = self.store.get_binding()
        if not binding or not binding.get("enabled"):
            return False
        # Share one paced sender; alternate queues so neither can starve the other.
        notification_first = getattr(self, "_notification_first", False)
        claimers = (self.store.claim_notification, self.store.claim_send) if notification_first else (self.store.claim_send, self.store.claim_notification)
        reply = claimers[0]() or claimers[1]()
        if reply is None:
            return False
        self._notification_first = "notification_id" not in reply

        def finish(status, error=None, **kwargs):
            if "notification_id" in reply:
                self.store.finish_notification(reply["notification_id"], status, error, **kwargs)
            else:
                self.store.finish_send(reply["message_id"], status, error, reply_id=reply.get("reply_id"), **kwargs)
        age = reply.get("context_age_seconds")
        try:
            response = self.client.send(binding, reply)
        except BridgeError as error:
            if error.code == "http_rate_limited":
                finish("failed", error.code, evidence={"http_status": 429,
                       "retry_delay": error.retry_delay, "context_age_seconds": age})
            else:
                status = error.code if error.code in ("auth_required", "context_required") else (
                    "failed" if error.code in ("endpoint_rejected", "dns_rejected", "binding_invalid", "invalid_reply", "rate_limited") or error.code.startswith("media_") else "uncertain")
                details = {"evidence": {"http_status": error.http_status, "context_age_seconds": age}} if hasattr(error, "http_status") else {}
                finish(status, error.code, **details)
            self._record_error(error.code)
            return True
        except (UnicodeError, ValueError, TypeError, OverflowError):
            finish("uncertain", "response_invalid")
            self._record_error("response_invalid")
            return True

        error = _application_error(response, sendmessage=True)
        if not error:
            from .message_format import reference_id
            if not reference_id(response.get("message_id")):
                error = "missing_message_id"
        if error:
            status = {"auth_required": "auth_required", "context_required": "context_required",
                      "possible_context_expired": "context_required", "response_invalid": "uncertain",
                      "missing_message_id": "uncertain"}.get(error, "failed")
            evidence = {"http_status": 200, "context_age_seconds": age}
            if isinstance(response, dict):
                for key in ("ret", "errcode"):
                    value = response.get(key)
                    if type(value) is int and -(2**31) <= value < 2**31:
                        evidence[key] = value
            finish(status, error, evidence=evidence)
            self._record_error(error, stale=isinstance(response, dict) and
                               (response.get("ret") == -14 or response.get("errcode") == -14))
        else:
            finish("accepted")
            if response.get("message_id") and hasattr(self.store, "remember_sent_quote"):
                try:
                    self.store.remember_sent_quote(str(response["message_id"]), reply)
                except BridgeError:
                    pass  # Quote cache cannot change an accepted send result.
            self.store.record_error(None)
        return True


def _read_import_file(path: Path) -> bytes:
    descriptor = None
    try:
        from wechat2dot.platform import safe_open, reject_links
        absolute = reject_links(path)
        descriptor = safe_open(absolute, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise BridgeError("binding_invalid")
        with os.fdopen(descriptor, "rb") as source:
            descriptor = None
            raw = source.read(MAX_IMPORT_BYTES + 1)
        if len(raw) > MAX_IMPORT_BYTES:
            raise BridgeError("binding_invalid")
        return raw
    except ValueError:
        raise BridgeError("binding_invalid") from None
    except OSError:
        raise BridgeError("import_failed") from None
    finally:
        if descriptor is not None:
            os.close(descriptor)


def load_existing_binding(source_path, account_id=None) -> dict:
    """Read only an explicitly authorized file and its documented sync sibling.

    No directory traversal, credential discovery, environment interpolation or
    automatic QR login is performed. The caller must never print this return value.
    """
    try:
        path = Path(source_path).expanduser()
        if account_id is not None and (not isinstance(account_id, str) or not _ID.fullmatch(account_id)):
            raise BridgeError("binding_invalid")
        raw = _read_import_file(path)
        if path.suffix.lower() == ".json":
            data = _json_object(raw, "binding_invalid")
            account = account_id or path.stem
            if not account_id and account in ("credentials", "accounts"):
                raise BridgeError("binding_invalid")
            binding = {"id": account, "owner": data.get("userId"), "token": data.get("token"),
                       "base_url": data.get("baseUrl") or DEFAULT_BASE_URL, "cursor": ""}
            sibling = path.with_name(path.stem + ".sync.json")
            try:
                sync_raw = _read_import_file(sibling)
            except BridgeError as error:
                if error.code != "import_failed" or sibling.exists():
                    raise
            else:
                binding["cursor"] = _json_object(sync_raw, "binding_invalid").get("get_updates_buf", "")
            return _binding(binding)
        if path.suffix.lower() != ".toml":
            raise BridgeError("binding_invalid")
        try:
            config = tomllib.loads(raw.decode("utf-8"))
        except (UnicodeError, ValueError, RecursionError):
            raise BridgeError("binding_invalid") from None
        candidates = []
        projects = config.get("projects", [])
        if not isinstance(projects, list):
            raise BridgeError("binding_invalid")
        for project in projects:
            if not isinstance(project, dict) or not isinstance(project.get("platforms", []), list):
                raise BridgeError("binding_invalid")
            for platform in project.get("platforms", []):
                if not isinstance(platform, dict) or platform.get("type") != "weixin":
                    continue
                options = platform.get("options")
                if not isinstance(options, dict):
                    raise BridgeError("binding_invalid")
                if account_id is None or options.get("account_id", "default") == account_id:
                    candidates.append(options)
        if len(candidates) != 1:
            raise BridgeError("binding_ambiguous" if len(candidates) > 1 else "binding_invalid")
        options = candidates[0]
        allow_from = options.get("allow_from")
        if isinstance(allow_from, str):
            owners = [owner.strip() for owner in allow_from.split(",") if owner.strip()]
        elif isinstance(allow_from, list):
            owners = allow_from
        else:
            owners = []
        if len(owners) != 1 or options.get("route_tag"):
            raise BridgeError("binding_invalid")
        return _binding({"id": options.get("account_id", "default"), "owner": owners[0],
                         "token": options.get("token"), "base_url": options.get("base_url") or DEFAULT_BASE_URL,
                         "cursor": ""})
    except BridgeError:
        raise
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise BridgeError("binding_invalid") from None
