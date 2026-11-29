#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""clearflight custom module: clearflight_version_bump

Takes the current version plus a bump strategy and computes the next version, for
downstream steps to reference via register:

    - name: next
      module: clearflight_version_bump
      args: { version: "1.4.2", part: minor }
      register: ver
    - name: show
      module: debug
      args: { msg: "next = {{ ver.next_version }}" }
"""
from __future__ import annotations

import json
import os
import re
import sys

DOCUMENTATION = """
module: clearflight_version_bump
short_description: Compute the next semantic version by patch / minor / major
description:
  - Parses X.Y.Z (a v prefix and pre-release suffix are allowed), bumps the given
      part and zeroes the lower ones.
  - Read-only, always returns changed=false; downstream steps consume the result via register.
options:
  version:
    description: Current version, e.g. 1.4.2 / v2.0.0
    type: str
    required: true
  part:
    description: Which part to bump
    type: str
    default: patch
    choices: [patch, minor, major]
  prefix:
    description: Output prefix, defaults to the v from the input (empty if absent)
    type: str
    default: ""
author: clearflight
"""

EXAMPLES = """
- name: next
  module: clearflight_version_bump
  args: { version: "1.4.2", part: minor }
  register: ver

- name: tag
  module: shell
  args: { cmd: "echo {{ ver.next_version }}" }
"""

RETURN = """
current_version:
  description: Normalized current version (without prefix)
  type: str
  returned: always
next_version:
  description: Computed next version (with prefix)
  type: str
  returned: always
part:
  description: The part bumped this time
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

_VER_RE = re.compile(r"^(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)"
                     r"(?P<rest>[-+].*)?$")


def main() -> None:
    module = AnsibleModule(
        argument_spec={
            "version": {"type": "str", "required": True},
            "part": {"type": "str", "default": "patch",
                     "choices": ["patch", "minor", "major"]},
            "prefix": {"type": "str", "default": ""},
        },
        supports_check_mode=True,
    )
    p = module.params
    raw = str(p["version"]).strip()
    part = str(p.get("part") or "patch")
    prefix = str(p.get("prefix") or "")
    if not prefix and raw[:1].lower() == "v":
        prefix = "v"

    m = _VER_RE.match(raw.lstrip("vV"))
    if not m:
        module.fail_json(msg=f"Cannot parse version (expected X.Y.Z): {raw!r}",
                         current_version=raw, next_version="", part=part)
        return

    major, minor, patch = (int(m.group("major")), int(m.group("minor")), int(m.group("patch")))
    if part == "major":
        major, minor, patch = major + 1, 0, 0
    elif part == "minor":
        minor, patch = minor + 1, 0
    else:
        patch += 1
    current = f"{int(m.group('major'))}.{int(m.group('minor'))}.{int(m.group('patch'))}"
    nxt = f"{prefix}{major}.{minor}.{patch}"

    module.exit_json(changed=False, msg=f"{current} --{part}--> {nxt}",
                     current_version=current, next_version=nxt, part=part)


if __name__ == "__main__":
    main()
