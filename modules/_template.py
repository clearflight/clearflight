#!__CLEARFLIGHT_SHEBANG__
# -*- coding: utf-8 -*-
"""clearflight custom module: __CLEARFLIGHT_MODULE_NAME__

Copy this file to modules/<name>.py and rename the module. Only three places need edits:

1. The three documentation blocks below: DOCUMENTATION / EXAMPLES / RETURN
   (rendered by the Modules page)
2. The argument_spec in main()
3. The business logic in main()

The `try: from ansible.module_utils.basic import AnsibleModule` compatibility shim
above is a fixed skeleton -- copy it verbatim and do not touch it: it makes this
module runnable both on machines with ansible installed and without it
(the built-in executor).

Two conventions for custom modules (generic CI/CD building blocks), follow them:
1. **Never put secrets in the return value**: tokens / passwords are only used for
   calls (e.g. `-Dsonar.login`); do not include tokens in the exit_json dict. Mask
   them with `***` in logs/messages so they do not leak into step results.
2. **Value artifacts must return clean values**: results produced by the module
   (report URL, URL, version number, ...) should be emitted directly as a return
   key, so downstream steps can reference it with `{{ reg.key }}` without writing
   a file.
"""
from __future__ import annotations

import json
import os
import sys

DOCUMENTATION = """
module: __CLEARFLIGHT_MODULE_NAME__
short_description: TODO one line describing what this module does
description:
  - TODO details: what it does, when it counts as changed, what makes it fail
options:
  name:
    description: TODO argument description
    type: str
    default: world
author: TODO your name
"""

EXAMPLES = """
# usage in a workflow
- name: __CLEARFLIGHT_MODULE_NAME__
  module: __CLEARFLIGHT_MODULE_NAME__
  args:
    name: world

# equivalent ansible task form
- name: __CLEARFLIGHT_MODULE_NAME__
  __CLEARFLIGHT_MODULE_NAME__:
    name: world
"""

RETURN = """
msg:
  description: result message
  type: str
  returned: always
"""

# ---------------------------------------------------------------------------
# Compatibility shim: use the official AnsibleModule when ansible is available,
# otherwise a minimal stand-in. Do not modify this block.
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
            # TODO add arguments here: {"type": "str", "required": True}
        },
        supports_check_mode=True,
    )
    name = str(module.params.get("name") or "world")

    # check_mode: only report "what would happen", never actually change anything
    if module.check_mode:
        module.exit_json(changed=False, msg=f"[check] would process {name}", name=name)

    # TODO write the real logic here; changed=True if something changed, else False
    module.exit_json(changed=False, msg=f"Done: {name}", name=name)


if __name__ == "__main__":
    main()
