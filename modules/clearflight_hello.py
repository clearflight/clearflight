#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""clearflight custom module template: clearflight_hello

This is **the skeleton to copy when writing a new module**. The whole file depends
only on the standard library, so it runs on the ansible backend and on the built-in
executor (machines without ansible) alike.

Usage (in a workflow):

    - name: greet
      module: clearflight_hello
      args: { name: clearflight }

After copying, only three places need edits: the DOCUMENTATION / EXAMPLES / RETURN
blocks and the business logic in main(); keep the compatibility shim above as is.
"""
from __future__ import annotations

import json
import os
import sys

DOCUMENTATION = """
module: clearflight_hello
short_description: Say hello and optionally write the greeting to a file idempotently
description:
  - Minimal usable custom module example, showing arguments, idempotency, check_mode and the failure path.
  - Without path it is a read-only operation (changed=false); with path it reports changed
    only when the content differs.
options:
  name:
    description: Who to greet
    type: str
    default: world
  path:
    description: Optional. Write the greeting to this file (relative to the workspace);
      unchanged if it already has the same content
    type: path
    required: false
  fail:
    description: When true, fail on purpose to exercise the failure path and alerts
    type: bool
    default: false
author: clearflight
"""

EXAMPLES = """
# usage in a workflow
- name: greet
  module: clearflight_hello
  args: { name: clearflight }

# equivalent ansible task form
- name: greet
  clearflight_hello:
    name: clearflight
    path: build/greeting.txt
"""

RETURN = """
greeting:
  description: The generated greeting
  type: str
  returned: always
path:
  description: The file actually written (empty when path is not given)
  type: str
  returned: always
"""

# ---------------------------------------------------------------------------
# Compatibility shim: use the official AnsibleModule when ansible is available,
# otherwise a minimal stand-in.
# When writing a new module, **copy this block verbatim**, do not modify it.
# ---------------------------------------------------------------------------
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
# Business logic
# ---------------------------------------------------------------------------


def main() -> None:
    module = AnsibleModule(
        argument_spec={
            "name": {"type": "str", "default": "world"},
            "path": {"type": "path", "required": False},
            "fail": {"type": "bool", "default": False},
        },
        supports_check_mode=True,
    )
    name = str(module.params.get("name") or "world")
    path = module.params.get("path") or ""
    greeting = f"hello {name}"

    if module.params.get("fail"):
        module.fail_json(msg=f"Failing on purpose: {greeting}", greeting=greeting)

    if not path:
        module.exit_json(changed=False, msg=greeting, greeting=greeting, path="")

    if module.check_mode:
        module.exit_json(changed=False, msg=f"[check] would write {path}",
                         greeting=greeting, path=path)

    try:
        old = ""
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as fh:
                old = fh.read()
    except OSError as exc:
        module.fail_json(msg=f"Failed to read {path}: {exc}", greeting=greeting, path=path)
        return

    if old == greeting + "\n":
        module.exit_json(changed=False, msg=greeting, greeting=greeting, path=path)

    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(greeting + "\n")
    except OSError as exc:
        module.fail_json(msg=f"Failed to write {path}: {exc}", greeting=greeting, path=path)
        return

    module.exit_json(changed=True, msg=f"{greeting} -> {path}",
                     greeting=greeting, path=path)


if __name__ == "__main__":
    main()
