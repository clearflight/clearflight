# Contributing

Thanks for your interest. A few things to know before you start — most of them are enforced by
tests, so reading this page once saves a red CI run.

## The rulebook

Read [`docs/CONVENTIONS.md`](docs/CONVENTIONS.md) first. It records the conventions that are **not negotiable**,
with the reason behind each:

- **English only** — code, comments, documents, commits. The three exceptions (the two locale
  packs, the bootstrap fallback dictionary, and tests that assert on those packs) are listed there.
- **No CLI** — `python -m clearflight` only starts the service. Do not add command-line entry
  points; automation belongs on the REST API.
- **One name** — everything is `clearflight`. The historical names are forbidden tokens, and
  `tests/test_naming.py` scans the whole tree for them.
- **Frozen baseline** — `clearflight/migrations/m0001_initial.py` is checksum-verified. Schema
  changes are new `m0002+` files with idempotent DDL only.
- **The browser-storage and naming sweeps** — match by key shape, never enumerate old names.

## Development setup

```bash
# Python 3.10+, PostgreSQL 15+ running locally
createdb clearflight
export CLEARFLIGHT_DB_URL=postgresql://127.0.0.1:5432/clearflight
pip3 install -r requirements.txt -r requirements-dev.txt
bash start.sh        # http://127.0.0.1:8899
```

`requirements-dev.txt` is what the suite needs (pytest, httpx, flake8) and is not part of the
service's runtime set — installing only `requirements.txt` gets you a running service that cannot
run its own tests.

The front end is **zero-build**: native ES modules under `web/`, no npm, no bundler. Edit and
refresh.

## Tests

The tests need a PostgreSQL server; `tests/_pg.py` creates a temporary database per run and drops
it afterwards. `pytest` with no arguments runs the whole suite — `pytest.ini` scopes collection to
`tests/`, so the real checkouts the service writes under `var/` are never collected.

```bash
# after changing Python
pytest tests -q --ignore=tests/test_ui_smoke.py
pytest tests/test_ui_smoke.py

# after touching web/ (real browser, real rendering)
pytest tests/test_uiux_250.py tests/test_uiux_251.py tests/test_uiux_252.py \
       tests/test_uiux_253.py tests/test_uiux_254.py tests/test_uiux_255.py tests/test_uiux_256.py \
       tests/test_uiux_257.py

# component / template / evidence pages
pytest tests/test_ui_component_templates.py tests/test_ui_ledger.py
```

The browser layers need `playwright` (`pip install -r requirements-dev.txt && playwright install
chromium`) and skip automatically when it is absent.

## CI

Every push and pull request runs [`.github/workflows/test.yml`](.github/workflows/test.yml): two
jobs on a real PostgreSQL 16 service container — lint + the service-layer suite (on **3.10 and
3.11**, which is what keeps the "Python 3.10+" claim honest), and the browser suites. It runs the
same commands documented above, so a red run means the same command is red on your machine. For a
reproducible environment, `pip install -r requirements.lock` (the versions the release was tested
against) instead of `requirements.txt`.

## Commits

Conventional prefix (`feat:` / `fix:` / `docs:` / `test:` / `chore:`), a one-line summary that
states the rule rather than the diff ("only offer what the reader may do", not "hide buttons"),
then the reasoning — *why* this is the right shape, and which failure taught it.

## Architecture in one paragraph

Single FastAPI process serving both the API and the static UI; PostgreSQL holds all state;
`engine.py` advances stage and step DAGs through DB rows so a restart is a pause, not a loss;
execution goes through `ansible-runner` when available or a built-in local executor otherwise.
See [`docs/CODE-STRUCTURE.md`](docs/CODE-STRUCTURE.md) for the "to change X, look here" map.
