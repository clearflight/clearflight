#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""clearflight custom module: clearflight_http_check

The most common gate in CI: request a URL, assert on the status code / response
body, and fail when the assertion does not hold.
Pure standard library (urllib), runs on both backends.
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request

DOCUMENTATION = """
module: clearflight_http_check
short_description: Request a URL and assert on status code / body (HTTP gate)
description:
  - Sends an HTTP request and checks the status code is in the expected set and
    the body contains the given string.
  - Read-only, always returns changed=false; when the assertion fails it sets failed=true
    and puts the response into msg for troubleshooting.
options:
  url:
    description: The URL to request
    type: str
    required: true
  status:
    description: Expected status code(s), either an int or a list of ints
    type: raw
    default: [200]
  contains:
    description: Optional. Requires the response body to contain this substring (empty means no body check)
    type: str
    default: ""
  method:
    description: HTTP method
    type: str
    default: GET
    choices: [GET, HEAD, POST]
  headers:
    description: Optional. Extra request headers
    type: dict
    default: {}
  timeout:
    description: Timeout in seconds
    type: int
    default: 10
author: clearflight
"""

EXAMPLES = """
- name: gate
  module: clearflight_http_check
  args:
    url: https://example.com/healthz
    status: [200, 204]
    contains: OK
    timeout: 5
  retries: 3
  retry_delay: 5
"""

RETURN = """
status_code:
  description: Actual status code; 0 when the request raised
  type: int
  returned: always
elapsed_ms:
  description: Request duration in milliseconds
  type: int
  returned: always
url:
  description: Requested URL
  type: str
  returned: always
"""

try:
    from ansible.module_utils.basic import AnsibleModule
except ImportError:  # pragma: no cover - only used when ansible is absent

    def _load_args() -> dict:
        raw = os.environ.get("ANSIBLE_MODULE_ARGS", "")
        if not raw and not sys.stdin.isatty():
            raw = sys.stdin.read()
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except ValueError:
            return {}
        if isinstance(data, dict):
            return data.get("ANSIBLE_MODULE_ARGS") or data
        return {}

    class AnsibleModule:  # type: ignore[no-redef]
        """Minimal AnsibleModule: read args from stdin/env, emit JSON on stdout."""

        def __init__(self, argument_spec=None, supports_check_mode=False, **_kw):
            args = _load_args()
            self.check_mode = bool(args.get("_ansible_check_mode", False))
            self.params = {}
            for key, opt in (argument_spec or {}).items():
                opt = opt or {}
                if key not in args or args[key] is None:
                    if opt.get("required"):
                        self._emit(failed=True, msg=f"Missing required argument: {key}")
                    self.params[key] = opt.get("default")
                    continue
                val = args[key]
                if "choices" in opt and val not in opt["choices"]:
                    self._emit(failed=True, msg=f"{key} must be one of {opt['choices']}, got {val!r}")
                self.params[key] = val

        def _emit(self, **kw):
            kw.setdefault("changed", False)
            print(json.dumps(kw, ensure_ascii=False))
            raise SystemExit(1 if kw.get("failed") else 0)

        def exit_json(self, **kw):
            self._emit(failed=False, **kw)

        def fail_json(self, **kw):
            self._emit(failed=True, **kw)


# ---------------------------------------------------------------------------


def _expect_codes(raw) -> list:
    if isinstance(raw, list):
        return [int(x) for x in raw]
    if isinstance(raw, str) and raw.strip().startswith("["):
        try:
            return [int(x) for x in json.loads(raw)]
        except ValueError:
            pass
    return [int(raw)]


def main() -> None:
    module = AnsibleModule(
        argument_spec={
            "url": {"type": "str", "required": True},
            "status": {"type": "raw", "default": [200]},
            "contains": {"type": "str", "default": ""},
            "method": {"type": "str", "default": "GET", "choices": ["GET", "HEAD", "POST"]},
            "headers": {"type": "dict", "default": {}},
            "timeout": {"type": "int", "default": 10},
        },
        supports_check_mode=True,
    )
    p = module.params
    url = str(p["url"])
    expect = _expect_codes(p.get("status"))
    contains = str(p.get("contains") or "")
    headers = dict(p.get("headers") or {})

    result = {"url": url, "changed": False, "status_code": 0, "elapsed_ms": 0}

    if module.check_mode:
        module.exit_json(msg=f"[check] would request {url}, expecting {expect}", **result)

    req = urllib.request.Request(url, method=str(p.get("method") or "GET"), headers=headers)
    started = time.time()
    body = ""
    try:
        with urllib.request.urlopen(req, timeout=int(p.get("timeout") or 10)) as resp:
            code = int(resp.getcode())
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        code = int(exc.code)
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:
            body = ""
    except Exception as exc:
        result["elapsed_ms"] = int((time.time() - started) * 1000)
        module.fail_json(msg=f"Request to {url} failed: {type(exc).__name__}: {exc}", **result)
        return

    result["status_code"] = code
    result["elapsed_ms"] = int((time.time() - started) * 1000)

    if code not in expect:
        module.fail_json(msg=f"Status code {code} not in expected {expect} ({url})", **result)
        return
    if contains and contains not in body:
        module.fail_json(
            msg=f"Response body does not contain {contains!r} "
                f"({url}, first 200 bytes: {body[:200]!r})",
            **result)
        return
    module.exit_json(msg=f"{url} -> {code} ({result['elapsed_ms']}ms)", **result)


if __name__ == "__main__":
    main()
