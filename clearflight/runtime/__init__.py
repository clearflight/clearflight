"""Trusted runtime helpers copied into a run's script context directory.

These files are **not** part of the service API. They are handed to `clearflight_python_script`, which
copies them next to `context.json` so a script can `import clearflight` and so the process can be
confined before the first line of user code runs.

Contract (all three sides must agree):
- `clearflight/script_context.py` writes `context.json`, `credentials.json` and these files;
- `modules/clearflight_python_script.py` launches `launcher.py` with the user script as its argument;
- `launcher.py` installs `_clearflight_guard.py`, publishes `_clearflight_sdk.py` as the
  `clearflight` module, then runs the script with `runpy` and writes the script's outputs back for
  the module to pick up.

Both runtime modules carry a `_clearflight_` prefix on purpose. They used to be `sdk.py` and
`guard.py`, which are ordinary names a repository may legitimately use itself: because the
launcher imports them before appending the script's directory to `sys.path`, a script's own
`sdk.py` was silently replaced by ours, and the error a user saw (`module 'sdk' has no attribute
...`) never mentioned ClearFlight. The prefix keeps the "the script directory cannot shadow the
runtime" guarantee without claiming two common names; `sys.modules` still exposes it as
`clearflight`.
"""
