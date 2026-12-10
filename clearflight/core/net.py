"""Outbound HTTP safety for service-initiated requests (notifications).

The service is the *caller* here, not the callee, so the usual web-facing protections do not
apply. A workflow author can point a webhook at anything: ``file://``, the instance metadata
service, an internal admin API. This module is the single choke point that decides what the
service is allowed to reach.

Defence in layers:

- **Scheme / host** (``assert_scheme``): only ``http``/``https``, host must be present. This is
  the early, readable refusal, and the only check run at *workflow submission* time.
- **Connect-time peer check** (``_SafeHTTPConnection``): after the socket is established, the
  *actual* peer address is validated. Doing it here rather than after ``getaddrinfo`` closes the
  DNS-rebinding gap -- a name that resolves to a public IP at validation time and a private IP
  at connect time is refused at the one point that cannot be raced.
- **No redirects** (``_NoRedirect``): a 30x to an internal address is a failure, not a pass.
- **Header whitelist** (``whitelist_headers``): a workflow cannot smuggle ``Host``, ``Cookie``
  or proxy headers into whatever it reaches.

Private-network egress is refused by default but can be explicitly allowed via
``CLEARFLIGHT_NOTIFY_ALLOW_PRIVATE`` (``notify.allow_private``). That is for on-premises
deployments whose webhook lives on the internal network; the default stays closed so the
out-of-the-box behaviour cannot read cloud metadata or probe the local subnet.
"""
from __future__ import annotations

import http.client
import urllib.request
from ipaddress import ip_address
from typing import Any, Dict
from urllib.parse import urlsplit

ALLOWED_SCHEMES = ("http", "https")

#: Request headers a workflow author may set on a webhook. Everything else is refused so a
#: workflow cannot smuggle Host / Cookie / proxy headers into an internal service.
ALLOWED_HEADERS = frozenset({"content-type", "authorization", "user-agent"})

#: ``X-*`` is allowed for signing conventions (X-Signature, ...) but proxy-spoofing headers
#: stay blocked even though they share the prefix.
_BLOCKED_X_PREFIXES = ("x-forwarded-", "x-real-ip", "x-proxy", "x-client-ip")


class NetPolicyError(ValueError):
    """A URL or header was refused by the outbound policy."""


def _reject_private(ip: str) -> None:
    addr = ip_address(ip)
    # `not is_global` is the strict test: it refuses RFC 6598 CGNAT (100.64.0.0/10), the
    # documentation and benchmarking ranges, and every other non-public space in one
    # clause, without the blind spot the private/link-local/etc. flags leave around
    # carrier-grade NAT (R-02). Multicast and reserved stay explicit because their
    # `is_global` flag is not a reliable public/private signal -- multicast reports True
    # and NAT64 (64:ff9b::/96) is reserved yet global -- so they must not slip back in.
    if not addr.is_global or addr.is_multicast or addr.is_reserved:
        raise NetPolicyError(f"refusing a non-public address: {ip}")


def assert_scheme(url: str) -> str:
    """Validate scheme + host only (no DNS). Safe to call at workflow submission time."""
    parts = urlsplit(url or "")
    if parts.scheme.lower() not in ALLOWED_SCHEMES:
        raise NetPolicyError(f"unsupported scheme {parts.scheme!r} (http/https only)")
    if not parts.hostname:
        raise NetPolicyError("url has no host")
    return url


def whitelist_headers(headers: Any) -> Dict[str, str]:
    """Return the subset of request headers a webhook may set, raising on any other name.

    The fixed allow-list covers the essentials; a custom ``X-*`` header (e.g. a webhook
    signature) is also allowed, since that is a common signing convention. Everything that
    can reroute or impersonate a request -- ``Host``, ``Cookie``, proxy headers -- is refused.
    """
    out: Dict[str, str] = {}
    for k, v in (headers or {}).items():
        name = str(k)
        folded = name.casefold()
        custom_x = folded.startswith("x-") and not any(
            folded.startswith(p) for p in _BLOCKED_X_PREFIXES)
        if folded not in ALLOWED_HEADERS and not custom_x:
            raise NetPolicyError(f"webhook header not allowed: {name!r}")
        out[name] = str(v)
    return out


class _SafeHTTPConnection(http.client.HTTPConnection):
    def connect(self) -> None:
        super().connect()
        _reject_private(self.sock.getpeername()[0])  # type: ignore[arg-type]


class _SafeHTTPSConnection(http.client.HTTPSConnection):
    def connect(self) -> None:
        super().connect()
        _reject_private(self.sock.getpeername()[0])  # type: ignore[arg-type]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: N802
        raise NetPolicyError(f"refusing to follow redirect to {newurl!r}")


class _SafeHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):  # noqa: N802
        return self.do_open(_SafeHTTPConnection, req)


class _SafeHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):  # noqa: N802
        return self.do_open(_SafeHTTPSConnection, req, context=self._context)


#: Default opener: private-network egress refused, redirects refused.
_strict_opener = urllib.request.build_opener(
    _SafeHTTPHandler, _SafeHTTPSHandler, _NoRedirect)

#: Explicitly-allowed-private opener: scheme + no-redirect still enforced, but the peer is not
#: filtered. Used only when `notify.allow_private` is on.
_lenient_opener = urllib.request.build_opener(
    urllib.request.HTTPHandler, urllib.request.HTTPSHandler, _NoRedirect)


def safe_urlopen(req: urllib.request.Request, timeout: float, allow_private: bool = False):
    """Open `req` through the outbound policy. Raises NetPolicyError on a refused target."""
    assert_scheme(req.full_url)
    opener = _lenient_opener if allow_private else _strict_opener
    return opener.open(req, timeout=timeout)
