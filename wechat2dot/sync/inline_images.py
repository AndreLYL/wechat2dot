"""Download an optional Markdown image with a fresh, public IP pin at each hop."""

import re
import time
from urllib.parse import urljoin, urlsplit

from wechat_dot_bridge.net_transport import (
    NetworkFailure,
    request,
    resolve_addresses,
)

MAX_IMAGES = 4
MAX_BYTES = 10 * 1024 * 1024
_TIMEOUT = 15
_REDIRECTS = {301, 302, 303, 307, 308}
_MEDIA_TYPE = re.compile(r"image/[a-z0-9!#$&^_.+-]+", re.ASCII)


def _location(url):
    if (
        not isinstance(url, str)
        or not url
        or len(url) > 8192
        or any(ord(c) <= 32 or ord(c) == 127 or c == "\\" for c in url)
    ):
        raise NetworkFailure("image_url_invalid")
    try:
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or parts.port not in (None, 443)
            or "%" in parts.netloc
        ):
            raise ValueError
        host = parts.hostname.encode("idna").decode("ascii")
        target = parts.path or "/"
        if parts.query:
            target += "?" + parts.query
        target.encode("ascii")  # MarkdownIt percent-encodes the original URL.
    except (ValueError, UnicodeError):
        raise NetworkFailure("image_url_invalid") from None
    return host, target


def download_image(url, *, dns="system"):
    deadline = time.monotonic() + _TIMEOUT

    def remaining():
        left = deadline - time.monotonic()
        if left <= 0:
            raise NetworkFailure("timeout")
        return left

    for _ in range(6):
        host, target = _location(url)
        addresses = resolve_addresses(host, dns=dns, timeout=remaining())
        result = request(
            host,
            addresses,
            "GET",
            target,
            None,
            {"Accept": "image/*"},
            timeout=remaining(),
            max_response=MAX_BYTES,
            body_statuses={200},
        )
        if result.status in _REDIRECTS:
            location = result.header("location")
            if not location or any(
                ord(c) <= 32 or ord(c) == 127 or c == "\\" for c in location
            ):
                raise NetworkFailure("image_url_invalid")
            try:
                url = urljoin(url, location)
            except ValueError:
                raise NetworkFailure("image_url_invalid") from None
            continue
        mime = (result.header("content-type") or "").partition(";")[0].strip().lower()
        if result.status != 200 or not result.body or not _MEDIA_TYPE.fullmatch(mime):
            raise NetworkFailure("image_unavailable")
        return {"data": result.body, "name": "image", "kind": "image"}
    raise NetworkFailure("image_redirect_limit")
