## What this changes

<!-- One or two sentences. State the rule, not the diff: "a cancelled run stops its process",
     not "call killpg in backend.py". -->

## Why

<!-- The failure that taught it, or the requirement it serves. If it fixes an issue, link it. -->

## How to check it

<!-- The command or click path a reviewer can follow. "pytest tests/test_x.py" is enough when it
     proves the change; "open the Runs page and cancel a run" when only a browser shows it. -->

---

## Checklist

- [ ] `python -m flake8 clearflight modules tests` is clean
- [ ] `pytest tests -q` passes (or: the new case fails before the change and passes after it)
- [ ] A test covers the new behaviour — a bug fix without one is a bug that comes back
- [ ] User-visible strings are English in the code and added to **both** `zh-CN.js` and `zh-TW.js`
      (`tests/test_i18n.py` checks the key sets match)
- [ ] Documentation updated when behaviour, a field, a rule or a default changed
      (`docs/`; `docs/UPGRADE.md` for anything an operator must do)
- [ ] Schema changes are a new idempotent `m000N_*.py`; `m0001_initial.py` is checksum-frozen
- [ ] Commit messages follow `type(scope): summary` and explain *why*
