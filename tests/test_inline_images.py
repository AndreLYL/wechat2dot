import socket
import unittest
from unittest.mock import patch

from wechat_dot_bridge.net_transport import NetworkFailure, NetworkResponse
from wechat2dot.sync.inline_images import MAX_BYTES, download_image

PUBLIC = (
    socket.AF_INET,
    socket.SOCK_STREAM,
    socket.IPPROTO_TCP,
    "",
    ("93.184.216.34", 443),
)
LOCAL = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 443))


class InlineImageDownload(unittest.TestCase):
    def test_redirect_rechecks_every_address_before_contact(self):
        redirect = NetworkResponse(
            302, b"", ((b"Location", b"https://second.test/image"),)
        )
        with (
            patch("socket.getaddrinfo", side_effect=[[PUBLIC], [PUBLIC, LOCAL]]) as dns,
            patch(
                "wechat2dot.sync.inline_images.request", return_value=redirect
            ) as fetch,
        ):
            with self.assertRaisesRegex(NetworkFailure, "dns_blocked"):
                download_image("https://first.test/start")
        self.assertEqual(
            [call.args[0] for call in dns.call_args_list], ["first.test", "second.test"]
        )
        self.assertEqual(fetch.call_count, 1)

    def test_bounds_and_credential_free_requests_for_relative_redirect(self):
        responses = [
            NetworkResponse(301, b"", ((b"location", b"/image?p=1"),)),
            NetworkResponse(
                200, b"fixture", ((b"content-type", b"Image/PNG; fixture=yes"),)
            ),
        ]
        with (
            patch("socket.getaddrinfo", return_value=[PUBLIC]),
            patch(
                "wechat2dot.sync.inline_images.request", side_effect=responses
            ) as fetch,
        ):
            self.assertEqual(
                download_image("https://img.test/dir/start")["kind"], "image"
            )
        for call in fetch.call_args_list:
            self.assertEqual(call.args[5], {"Accept": "image/*"})
            self.assertLessEqual(call.kwargs["timeout"], 15)
            self.assertEqual(call.kwargs["max_response"], MAX_BYTES)
        self.assertEqual(fetch.call_args_list[-1].args[3], "/image?p=1")

    def test_rejects_nonimages_redirect_downgrade_credentials_and_timeout(self):
        for result in [
            NetworkResponse(200, b"x", ((b"content-type", b"text/html"),)),
            NetworkResponse(200, b"x", ()),
            NetworkResponse(302, b"", ((b"location", b"http://img.test/img"),)),
            NetworkResponse(302, b"", ((b"location", b"https://user@img.test/img"),)),
        ]:
            with (
                self.subTest(result=result),
                patch("socket.getaddrinfo", return_value=[PUBLIC]),
                patch(
                    "wechat2dot.sync.inline_images.request", return_value=result
                ) as fetch,
            ):
                with self.assertRaises(NetworkFailure):
                    download_image("https://first.test/img")
                self.assertEqual(fetch.call_count, 1)
        with patch(
            "wechat2dot.sync.inline_images.time.monotonic", side_effect=[100, 116]
        ):
            with self.assertRaisesRegex(NetworkFailure, "timeout"):
                download_image("https://first.test/img")
