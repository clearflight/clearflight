"""Outbound webhook SSRF policy (N-02).

Covers the `core.net` choke point: scheme/host refusal, private-address rejection at
connect time, no-redirects, and the request-header whitelist. The loopback end-to-end
cases use a real local HTTP server to prove that a refused target is never actually
sent a request body.
"""
from __future__ import annotations

import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

from clearflight.core import net

RECEIVED = []


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        RECEIVED.append(self.path)
        if self.path == "/redirect":
            self.send_response(302)
            port = self.server.server_address[1]
            self.send_header("Location", f"http://127.0.0.1:{port}/target")
            self.end_headers()
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *a):  # silence
        pass


def _req(url: str) -> urllib.request.Request:
    return urllib.request.Request(url, data=b"{}", method="POST")


class NetPolicyUnitTest(unittest.TestCase):
    def test_scheme_whitelist(self):
        for url in ("file:///etc/passwd", "ftp://example.com/x", "data:text/plain,x",
                    "gopher://example.com/", "javascript:alert(1)"):
            with self.assertRaises(net.NetPolicyError):
                net.assert_scheme(url)
        # http/https pass, including with credentials and a port
        net.assert_scheme("https://example.com/hook")
        net.assert_scheme("http://user:pass@example.com:8080/hook")

    def test_scheme_requires_host(self):
        for url in ("http://", "https:///path", "http:///no-host"):
            with self.assertRaises(net.NetPolicyError):
                net.assert_scheme(url)

    def test_private_addresses_rejected(self):
        for ip in ("127.0.0.1", "10.0.0.1", "172.16.0.1", "172.31.255.255",
                   "192.168.1.1", "169.254.169.254", "::1", "fe80::1",
                   "0.0.0.0", "::", "224.0.0.1",
                   # CGNAT and other non-global spaces the old flag test missed (R-02):
                   "100.64.0.1", "100.127.255.255", "100.100.100.100",
                   "192.0.2.1", "198.51.100.1", "203.0.113.1", "198.18.0.1",
                   "64:ff9b::7f00:1", "255.255.255.255"):
            with self.assertRaises(net.NetPolicyError):
                net._reject_private(ip)

    def test_public_address_allowed(self):
        # _reject_private only raises on non-public; a public IP is fine
        net._reject_private("8.8.8.8")
        net._reject_private("2606:4700:4700::1111")

    def test_header_whitelist(self):
        allowed = net.whitelist_headers(
            {"Authorization": "Bearer x", "Content-Type": "application/json",
             "X-Signature": "abc", "User-Agent": "clearflight"})
        self.assertEqual(allowed, {"Authorization": "Bearer x",
                                   "Content-Type": "application/json",
                                   "X-Signature": "abc", "User-Agent": "clearflight"})
        for bad in ("Host", "Cookie", "X-Forwarded-For", "X-Real-Ip",
                    "Proxy-Authorization", "Connection", "Referer"):
            with self.assertRaises(net.NetPolicyError):
                net.whitelist_headers({bad: "x"})


class NetPolicyEndToEndTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), _Handler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        RECEIVED.clear()

    def _url(self, path="/hook"):
        return f"http://127.0.0.1:{self.port}{path}"

    def test_loopback_refused_and_body_never_sent(self):
        with self.assertRaises(net.NetPolicyError):
            net.safe_urlopen(_req(self._url()), timeout=2)
        self.assertEqual(RECEIVED, [])

    def test_loopback_allowed_when_private_enabled(self):
        with net.safe_urlopen(_req(self._url()), timeout=2, allow_private=True) as resp:
            self.assertEqual(resp.status, 200)
        self.assertEqual(RECEIVED, ["/hook"])

    def test_redirect_refused_even_when_private_enabled(self):
        with self.assertRaises(net.NetPolicyError):
            net.safe_urlopen(_req(self._url("/redirect")), timeout=2, allow_private=True)


if __name__ == "__main__":
    unittest.main()
