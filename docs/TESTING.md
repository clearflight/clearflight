# Test coverage today, and the gaps (2026-10-24)

> Origin: in production, clicking "Credentials → Credential types" raised `t is not a function`, while
> **665 tests were green** at the time.
> This document answers three questions: why it was not caught, what has been added, and what gaps remain.

---

## 1. Why 665 tests did not stop a "click it and it explodes" bug

Three layers of cause, each more fundamental than the last.

### 1.1 The static check only covered one form

`tests/test_frontend_static.py` was added in 2026-09 to guard against "`t` being shadowed". But it matched
only this:

```python
DECL_RE = re.compile(r"\b(?:const|let|var)\s+t\s*=")
```

What exploded this time was a **function parameter**:

```js
function TypeRow(t) { ... t('Built-in') ... }        // clicking the "Credential types" tab
function openTypeDetail(t) { ... t('Type name') ... } // clicking "Detail"
async function askDeleteType(t) { ... t('Delete') ... } // clicking "Delete"
```

Parameter shadowing is more insidious than `const t =`: the definition looks entirely normal, and only
executing the `t('…')` line inside the body raises. A static check that misses this form only covers half
the rule.

**Fix**: the detector was rewritten to cover declarations / function parameters / arrow parameters
(including destructuring `[v, t]`, `({ t })`) / `catch (t)`, and it carries 12 subtests of its own (fed real
snippets, confirming it reports what it should and stays quiet about what it should). Verified against the
pre-fix snippets: all 3 hits found.

### 1.2 The front end had no "execution-level" tests at all

At the time only two files in `tests/` touched the front end:

| File | What it actually checks |
| --- | --- |
| `test_i18n.py` | Whether the three dictionaries' keys line up (pure text comparison) |
| `test_frontend_static.py` | Dangerous patterns in the source (pure regex) |

In other words: **no test had ever opened the page**. Whether it renders, whether clicking a tab blows up,
depended entirely on a human clicking. However dense the 665 backend cases are, they cannot reach a
`t(...)` call inside a browser.

This is not "coverage is not high enough"; **the layer did not exist**.

**Fix**: `tests/test_ui_smoke.py` starts a real service plus Chromium, opens each route, and collects
`pageerror` / console errors (see section 3).

### 1.3 "The API returned 200" was mistaken for "the page is fine"

This class of bug looks like: every endpoint correct, the page partially fails to render, and the front end
wraps it in `try/catch` showing a red error bar — clean backend logs, visible only to the user.

**Fix**: besides collecting JS errors, the smoke test asserts "no `.alert` error bar on the page", counting
a swallowed render failure as a failure too.

---

## 2. Backend: from "implemented" to "actually called"

Instrumenting `APIRoute.get_route_handler` to record `(method, path)` and running the full suite gave real
call coverage rather than "this string appears in a test file" — string matching fails both ways: a test
writes the concrete value `/api/v1/components/perm-comp` while the route is the template
`/api/v1/components/{name}`, which never matches; conversely, mentioning it in a comment counts as
"covered".

The plugin was a throwaway (a module-level patch that hooks the route handler and prints the
pairs never called); it is not shipped, but the technique is a dozen lines if the numbers below
need refreshing.

| | Before the extra tests | After |
| --- | --- | --- |
| Declared routes | 102 | 102 |
| Really called by tests | 84 (82%) | **100 (98%)** |
| Uncovered | 18 | 2 (SSE only) |

Among the 18 uncovered, the most glaring were features **just finished and never touched by any HTTP case**:

- The six Control release-standard endpoints (template ×4, status, preview)
- The four API-client endpoints (list / create / rotate / revoke)
- Component `refs`, schedule detail and edit, promoting/demoting a system admin
- Single-workflow compliance, creating/reading credential types, credential statistics, application
  detail, switching the workflow repository

All of them had service-layer tests, but **the service layer passing does not mean the endpoint works**:
dependency injection, `Depends` permissions, request-body schemas, and 422/409 status codes can only be
verified over HTTP.

### The two files added

`tests/test_control_api.py` (17 cases)

- Returns `null` when no template is configured; after a PUT a GET reads it back with the right `updated_by`
- An invalid rule returns 400 **and persists nothing** (validate-after-save is the most common mistake)
- `expected_version` optimistic locking returns 409, then succeeds with the right version
- PATCH changes only the level and not the rules; **the version does not increment** (the level is an
  operations switch, not template content)
- After DELETE it returns to `null`; all four writes return 403 to a developer
- `status` **evaluates even at `off`** (otherwise a freshly created template shows "all compliant" and you
  cannot judge whether to enable it)
- `preview` persists nothing
- `compliance` returns `enforced=false / reason=no_template` when unconfigured, and concrete violations once
  configured
- **End-to-end gate**: at `block`, `POST /releases` really returns 422 `policy_violation`; at `warn` it passes

`tests/test_api_gaps.py` (17 cases)

- Promoting/demoting a system admin, not demoting yourself (409), 403 for a non-system-admin, 404 for an
  unknown user
- Component refs: with no repository configured it returns `ok=false / error=no_repo` (not an exception)
- Schedule detail / edit / invalid cron 400 / 403 for a non-admin
- Creating and reading credential types, duplicate name 409, statistic fields
- Application detail carrying the current role, switching the workflow repository and its permissions
- SSE endpoints: **only registration and the `text/event-stream` declaration are asserted** (see below)

### Why SSE is only tested to "declaration"

`TestClient` goes through httpx's ASGI transport, which collects the whole response body before returning
— SSE is an infinite stream, and in testing it **hung for 6 minutes and had to be killed**. So:

- The HTTP layer only asserts "the route is registered and 200 is `text/event-stream`"
- The real stream is covered by browser smoke (opening the run detail page establishes an SSE connection,
  and failing to connect produces a console error)

A real documentation bug was fixed along the way: both SSE endpoints were declared as
`application/json` in OpenAPI (they return `StreamingResponse` without declaring `responses`), which breaks
generated clients.

---

## 3. Front end: a new layer of "opens, clicks, does not error"

`tests/test_ui_smoke.py` (13 cases, about 52 seconds): it starts its own instance (temporary data
directory, `CLEARFLIGHT_BACKEND=local`, scheduler and cleanup off) and visits each route with Chromium.

| Case | Coverage |
| --- | --- |
| Every route renders | 12 pages, each asserting: no `pageerror`, no console error, no `.alert` error bar, a page header present (against blank pages) |
| The credentials page's two tabs + the type row's three buttons | **This is the bug in question**: opening detail / edit / delete one by one, asserting dialog titles and contents |
| The run detail page's tabs | Really starts a `context-demo` run, waits for the terminal state, asserts the full set (overview / logs / artifacts / context / raw) is present, then clicks every tab that rendered — "skip the tabs that are missing" once turned a broken tab bar into a pass |
| Component card → release dialog | The most frequent entry point on the site; additionally asserts the repository info area exists |
| Schedule dialog with parameters (2.6.1) | Pick a component → the parameter form renders from the pipeline `vars`; prefilled with the binding's yml presets; switching to another binding changes the prefill (the only way to tell two bindings of the same pipeline apart) |
| Language switching | Simplified → English → traditional, asserting the sidebar copy really changed (the path that rebuilds the shell and remounts the route) |

A few design trade-offs:

- **Data must be created**: built-in credential types are read-only and have no edit/delete buttons.
  Without creating a custom type, the three exploding buttons cannot be reached.
- **A run must really be started**: opening the detail page on an empty database renders a 404, no tabs
  appear, and nothing is tested.
- **Skip without playwright**: it does not hold other environments back; CI runs it only when installed.

Reverse-verified once: changing `TypeRow(ty)` back to `(t)` turns this layer red immediately (1 failed).
Otherwise "a test was added" may just be a permanently green decoration.

---

## 4. Remaining gaps (by priority)

### P0 — real risk, worth the next round

1. **Front-end form submission paths**: the smoke test only verifies "it opens", never submits.
   Creating a component, creating a schedule, editing a component, and releasing (pressing confirm) have
   no automation. The symptom of that class is "the dialog looks fine but the save fails or writes the
   wrong field".
2. **CLI end to end**: `af run / af users / af config / af inputs` only have scattered pure-function
   tests, nothing that "really starts a process, runs the command, and checks the exit code and output".
3. **The permission matrix**: it is spread across files today (components, Control, schedules each tested
   separately). A table-driven "role × endpoint" test is missing, so a new endpoint is easy to forget.

### P1 — worth doing, but can wait

4. **Phone viewport**: this bug was hit by a user on their phone at home, and the smoke test only runs at
   1400px. Adding a 390px pass (checking only horizontal overflow and that key buttons are visible) is
   cheap.
5. **Multi-application isolation**: almost every existing case runs inside `default`. Leaking data across
   applications, and orphaned data after deleting an application, are untested.
6. **Missing i18n entries**: today only "en / zh-TW keys line up" is checked, not "keys used in the source
   exist" — `test_i18n.py` covers part of it, but dynamically composed keys cannot be tested.

### P2 — observe

7. **Concurrency**: rerun concurrency and two scheduler processes ticking together have single-point
   verification, but no load cases.
8. **Browser compatibility**: Chromium only.

---

## 5. How to run

```bash
# 1,580 passed / 1 skipped / 286 subtests in total, ~15min (each browser file is happier alone)
python3 -m pytest tests -q                                  # everything, ~11min; the browser files are happier alone
python3 -m pytest tests -q \
    --ignore=tests/test_ui_smoke.py --ignore=tests/test_uiux_250.py \
    --ignore=tests/test_uiux_251.py --ignore=tests/test_ui_component_templates.py \
    --ignore=tests/test_ui_workflow_source.py --ignore=tests/test_ui_component_list.py \
    --ignore=tests/test_ui_component_labels.py --ignore=tests/test_ui_release_labels.py \
    --ignore=tests/test_uiux_252.py --ignore=tests/test_uiux_253.py \
    --ignore=tests/test_uiux_254.py --ignore=tests/test_uiux_255.py \
    --ignore=tests/test_uiux_256.py --ignore=tests/test_uiux_257.py \
    --ignore=tests/test_ui_ledger.py   # backend layer: everything except the browser files
python3 -m pytest tests/test_ui_smoke.py -q                 # browser smoke, 13 passed / 12 subtests, ~52s
python3 -m pytest tests/test_uiux_250.py tests/test_uiux_251.py tests/test_uiux_252.py tests/test_uiux_253.py tests/test_uiux_254.py tests/test_uiux_255.py tests/test_uiux_256.py tests/test_uiux_257.py -q
# layout + copy + width/height + caret + console fill + run-page stability + list pager
# + reader-facing shell + personal credentials, 61 passed / 132 subtests, ~5min
python3 -m pytest tests/test_ui_ledger.py -q                 # release evidence tab + editor + YAML in a browser, 9 passed, ~30s
python3 -m pytest tests/test_ui_component_templates.py -q    # component templates + YAML in a browser, 12 passed, ~28s
python3 -m pytest tests/test_ui_workflow_source.py -q        # workflow source dialog + count line, 6 passed, ~6s
python3 -m pytest tests/test_components_db.py -q            # component registry create/export/delete, ~1s
python3 -m pytest tests/test_component_templates.py -q      # template schema / values / service / YAML / API, 55 passed, ~3s
python3 -m pytest tests/test_ledger_templates.py -q         # evidence schema / resolution / export / YAML / API, 51 passed, ~5s
python3 -m pytest tests/test_ledger_demo.py -q              # the bundled demo evidence template against a real CI/CD run, 16 passed, ~5s
python3 -m pytest tests/test_python_script.py -q            # clearflight_python_script security boundaries + end to end, ~9s
python3 -m pytest tests/test_script_context.py -q           # context bundle / SDK / audit hook, ~2s
```

`test_components_db.py` covers the component registry as it stands in 3.1.0: a create touches the database
only (no file appears next to the package), a yml written to disk is ignored on the next read, `GET
/{name}/yaml` returns export text that is never read back, the same name across applications is legal while
within one it is 409, deleting an application deletes its component rows, deletion is guarded by the release
evidence (409 / `force=true`), and concurrent readers see one consistent row set (`TestConcurrentReads`).

`test_python_script.py` (2.7.0) covers `clearflight_python_script`'s security boundary, and most cases assert
**refusal**: with no `CLEARFLIGHT_PY_SCRIPT_ALLOWED_HOSTS` every repository is unavailable; a host outside
the allow-list; credentials in the URL; `ssh://` / `ext::`; a ref starting with `-`; a branch (without
`allow_unpinned`); a short sha; `../` and a symlink to `/etc`; a sha256 mismatch. A few guard behaviour
rather than refusal: a `ref` that is an old commit **really** checks out that commit (not the branch head);
a timeout kills the **process group** (a `sleep` spawned by the script dies with it); the script cannot see
a `SECRET` injected into the step (an explicit `env:` entry is still visible); the network and `subprocess` open by
default (`allow_network: false` / `allow_subprocess: false` closing them) (`unshare -n` **raises** when unavailable rather than allowing); `run_as` really changes the uid; a second
call in the same run reuses the checkout instead of re-cloning. One engine-level case runs the module as an
ordinary step and asserts `commit` / `sha256` reach the step result — that also guards `_sandbox_env`
forwarding `allowed_hosts` to the module process, which fails with "no repository host is allowed" if the
forwarding is dropped.

`test_script_context.py` (2.8.0) covers the "programmable step" chain in three layers: the artifact layer
(`script_context.publish`) asserts `context.json` contains vars / params / earlier steps / inputs, that
secrets are redacted before writing, that the credentials file does not exist before the task starts, that
permissions are 0600, and that `sweep` removes the whole directory; the runtime layer runs the real
`launcher.py`, asserting the `import clearflight` read/write API, that unknown variables/credentials raise
with a hint, that `clearflight.fail` emits no traceback, that the script directory is importable but cannot
shadow `clearflight`, that writes outside the workspace / `subprocess` / sockets / `ctypes` are refused with
the switch named, that symlinks are `realpath`-resolved first, and that explicit switches allow them; the
module layer speaks the ansible protocol, asserting the context really reaches the script, that the
credentials file is deleted after reading, that `context: require` raises without a context, and that
`import clearflight` fails with `context: off`.

`test_rename_281.py` (2.8.1 / 2.9.0) guards the silent failures of "renaming only half way", all with
scanning assertions rather than behavioural ones:

| Case | What it guards |
|---|---|
| `TestServiceCodeStaysProtected` | The service's own code stays on the read-only list (`_service_paths` derives the package name from `__file__`; the version that hard-coded a literal **did not raise** after the rename, it simply stopped protecting) |
| `TestOldBrandIsGone` | No `ansible-flow` / `Ansible Flow` in `clearflight/**/*.py`, `web/**`, `modules/*.py` |
| `TestNoAfShortNamesRemain` | No `AF_` environment prefix, `af_session` / `af_csrf` cookies, `X-Af-` headers, `afc1.` tokens, `af.ui.prefs` storage keys, `{{ af.` template namespace, `x-af-context` contract field |
| `TestDatabaseIsPostgres` | The pool connects to the PostgreSQL in the configuration (`current_database()`) |

Why grep instead of running: one missed environment variable raises nothing, it just means "the
configuration is written but ineffective"; one missed cookie name invalidates every session while the API
still returns 200. Only a whole-repository scan catches those two.

`test_db.py` (2.15) is the connection layer plus two scanning rules. The connection layer runs against a
real database: rows are mappings, transaction commit/rollback, `executemany` with `ON CONFLICT`, `VACUUM`
outside a transaction, `?` being an ordinary character while `%` needs `%%` only in parameterised
statements. The scanning rules stop "quietly adding the adapter layer back": a `?` placeholder inside an
`execute`/`executemany` string turns it red; `import sqlite3` anywhere in `clearflight/**/*.py` turns it red.
`test_migrations.py` watches the structure itself: the table and index sets must match `EXPECTED_TABLES` /
`EXPECTED_INDEXES` (a missing table only surfaces at run time), and CHECK / UNIQUE / composite foreign-key
cascades must really reject.

`test_schedules.py` covers schedules: cron semantics, no catch-up, skipping overlaps, pause/resume,
permissions. `TestScheduleParams` (2.6.1) covers the "schedule with parameters" chain: parameters stored and
read, really reaching `runs.params` on trigger, the release path merging with the schedule's values
overriding pipeline presets, changing parameters leaving cron alone, `{}` meaning clear, a non-object 400,
and `pipeline_label` in the list distinguishing two bindings of the same pipeline (staging / prod) — that
also guards "match a binding by id, not by name", which fails if it goes back to `name or id`.

`test_uiux_250.py` ignores copy and looks only at geometry and colour: the top-bar width at 19 breakpoints
(**measuring the last control's right edge**, not `scrollWidth` — 2.5.0 fell over exactly that difference),
drawer reachability at 390×667, `title` coverage on truncated text, WCAG AA contrast, SSE first byte, and
the counting basis for credentials and runs.

`test_uiux_251.py` covers the retest round: the top bar at 19 widths from 360 to 1200 in both languages, no
full English sentence on the Chinese UI, stat cards holding badges rather than words, ☰/⋯ at 44px, unique
credential-type display names, and skeletons with structure. It also measures what 3.3.0 moved: the release
table's stage dots sit under their headers in both directions (≤1px), a card page is scrolled by the page
rather than by a pane, and the evidence search filters while keeping the caret in the box.

`test_uiux_252.py` (3.3.0) watches the run page **while a run is going**: a stage and a step the reader
opened survive a tab round trip, the log console is the same DOM node at the same scroll offset afterwards,
and three seconds of streaming changes neither the tab body nor the step's own live output while the count
in the tab strip follows. All three fail on the code before the fix, which is the point — "the page jumps
and flashes" has no exception to catch.

`test_uiux_253.py` (3.3.0) is the list pager, from a black-box report over the three lists (DEF-001…005):
41 credentials and 25 runs, so the pagination is real rather than mocked. Page 3 → Previous → page 2 with
page 2's rows; a delayed double click on Next sends one request, not two; the strip says `Page 2 · 21–40 of
78`; a refresh on `?page=3` stays on page 3; 50 rows per page shows all 41; both ends are disabled; a filter
and a page number coexist in the URL. All nine fail on the code before the fix.

`test_uiux_254.py` (3.3.0) is the field-help icon: the release dialog is the densest form in the product
(pipeline + version + a variable form), and it used to stack one grey explanation under each control. At
1280 the resting dialog has no explanation paragraph and at least four “?” — the three sentences that used
to be visible are in the DOM but hidden. Hovering one opens a bubble whose box is fully inside the viewport
on all four sides, moving the mouse away closes it, and at 390 a tap pins it, the page does not gain a
horizontal scrollbar, and tapping the title dismisses the bubble without closing the dialog.

`test_uiux_256.py` (3.3.0) is the reader-facing shell: a menu offers only what the reader may do, the
pager aligns with its table, modules are system-admin only, and every nav entry has a drawing.

`test_uiux_257.py` (3.3.x) is personal credentials end to end in a browser: a developer opens
"My credentials" from the sidebar (empty), opens the Run dialog for a workflow declaring
`user_credentials: [jira]`, sees "Not configured: jira", cannot start; adds the token on the
credentials page; the dialog stops warning and the run starts. A second account sees an empty
list — the token belongs to one person. It also asserts the plaintext never comes back into the
page.

`test_uiux_255.py` (3.3.0) is the empty-template preview (black-box DEF-006): create a template through
the dialog, add nothing, press Preview — the editor used to vanish behind `Spread syntax requires
...iterable[Symbol.iterator]`, because the form's body returned a single node when there were no fields and
an array when there were, and the caller spread it. The case walks that exact path and then asserts the
page is still alive (no page error, no error toast, Save still there, Edit still brings the field button
back), and a second case previews a template that *does* have fields, so a silent "renders nothing" cannot
pass as a fix. Both run against a real server with a real login. Worth knowing when writing the next one:
`.modal` animates `translateY(8px) scale(.99)` → `none`, and a click measured mid-flight can land beside a
15px “?” — the helpers wait for `transform: none` before touching anything inside a dialog.

`test_component_templates.py` (3.2.0) covers the template feature in three layers, and most cases are about
**refusing** the wrong thing: the schema (`"3"` is not a number, an option outside `options`, a duplicate
key gets a `loc` pointing at that field, a default that does not match its type, properties that do not
apply to a type are cleared so switching type cannot leave a stale `max_length`), the values (required empty
versus `0`/`false`, unknown keys rejected, a key the template no longer declares kept but not validated, a
removed field's value kept, a retyped field's value cleared only with `force`), the service (usage
counts, duplicate name 409, `check` writing nothing, delete requiring `detach`, export carrying
`template` + `custom`, filtering by template, cross-application isolation), and the YAML transport
(every attribute survives export -> import, defaults are omitted on the way out and filled back on the
way in, a taken name answers 409 with the owner's id/display/usage, a replace keeps the name and takes
the fields, a replace that would drop a value needs `force`, and `default: true` on a text field or
`required: "no"` is a 422 instead of a coerced value).

`test_ui_component_templates.py` (3.2.0) is the browser half of the same feature, and it exists because the
claims that matter are about what a person sees: the administrator gets the navigation entry and a member
does not (and the page says "administrators only" instead of rendering an empty editor), the editor lists
five fields in order with their key/type/badges, the preview is a real form with disabled controls, creating
a component with a required field empty puts the 422 message **under that field** and keeps the typing (then
the saved values are read back from the API — "it looked saved" is not evidence), the card prints four values
then `+2` with the hidden ones in the tooltip and a `1 required empty` hint, an empty optional field is left
off, the list view names the template and filters by it, and the page does not scroll sideways at 390px in
either language. Three cases (3.3.0) cover the file format: the download is a real `.yml` naming the
template and its first field, an import lands and closes the dialog, and an import over a taken name
offers "Replace it" — which then hits the data-loss confirmation, proven by reading the template back
(fields unchanged before the confirm, replaced after) and by checking the removed field's value still
sits on the component.

`test_ledger_templates.py` (3.3.0) covers the evidence in the same three layers, and one case is the red
line the feature is built on: **reading the evidence writes no rows** (every table's row count is compared
before and after a resolve). The schema layer refuses a key that is not an identifier, a duplicate key, a
field pointing at a section that does not exist, an unknown `run` field (the whitelist, not `getattr`), a
`stage` on a source that ignores it, a `pick` on the wrong source, and the caps. Uniqueness is checked from
both directions — one template per workflow, and rebinding onto a taken workflow is a 409 that names it —
and there is no fallback row to fall back to: a workflow with no template answers `{"template": null}`, not
404. Resolution covers each of the seven sources, `stage`/`step` exactness against highest-`seq` context, a
re-run's duplicate artifact (latest wins), the artifact glob matching both the prefixed `rel_path` and the
path minus its first segment, `report` value versus status, the four field states, `truncated` at 2,000
characters, a `../` ref refused, and the Markdown export escaping `|`. The YAML half is tested as a
contract rather than a string: export → import must give back the identical sections and fields (with
defaults omitted from the text and restored by the parser), an import onto a taken pipeline must answer
409 naming the owner, a replace must keep the template's name, a blank document / unknown key / empty
mapping key / duplicate key / non-text `ref` must each be a 422 with a `loc`, and the export endpoint
must carry `text/yaml` plus a filename.

`test_ledger_demo.py` (3.3.0) covers the template the demo application ships
(`examples/ledger-templates/springboot-cicd.json`), because a demonstration that quietly rots is worse
than none. Three angles: the fixture must stay a full demo (six sources, both fallbacks, an
emphasised field, a full-width one — trimming it turns this red); the seed installs it only where that
pipeline exists, once, and never over an administrator's edit; and a run of a CI/CD-shaped workflow —
a pinned commit, a four-field approval gate released through `submit_inputs`, a collected `dist/`, a
step report — leaves **not one of its 23 fields empty**, with the input values, the commit's origin and
the report's light asserted one by one.

`test_ui_ledger.py` (3.3.0) is the browser half: the tab exists for a configured pipeline (values, labels in
declared order, and the source line under each value) and **does not exist** for an unconfigured one, a
missing field draws its fallback and produces a warning line, the editor previews an unsaved draft against
the workflow's latest run, a save made through the UI is read back from the API (driving the field editor
with a mouse would make the assertions depend on its own markup), a member gets no navigation entry and the
page explains why, and the tab plus the editor fit 390px without scrolling sideways. Two more cases
drive the YAML round trip through the UI: "Export YAML" produces a downloadable `.yml` that names the
workflow, and "Import YAML" creates a template from pasted text (read back from the API, not from the
list pane) and — on a second import for the same pipeline — asks to replace the owner instead of
failing with a red line.

**Run the browser layer one file at a time**: each of those files starts a service plus Chromium, and
running them back to back in one process makes them all hit `TimeoutError` when the machine has other load
(CI neighbours, a large upload). Measured once this round: 18 failed / 22 passed in 9m39s (all stuck in
`wait_for_selector`), while separate runs gave 10 + 10 + 8 all passing in 30–45s each. When the failure
message is a timeout rather than an assertion, suspect CPU contention before the code. The full
`pytest tests -q` also runs them together, but there it is single-process sequential on an idle machine.
It starts its own instance (temporary data directory plus one minimal workflow) and touches no local data.

"The page opens" and "the page is correct" are two different things; these two layers cover the latter.

The browser layer depends on:

```bash
pip install -r requirements-dev.txt && playwright install chromium
```

When absent the file skips as a whole (`@unittest.skipUnless`) and does not turn everyone else red.

---

## 6. One lesson

The three failure points this time (`TypeRow` / `openTypeDetail` / `askDeleteType`) share one trait:
**the definition looks perfectly normal**. So "add a static rule" is not enough; the rule itself must be
verifiable — the detector now carries 12 subtests fed real snippets, confirming it reports what it should
and stays quiet about what it should not.

Likewise, "add a smoke test" is not enough; it must be reverse-verified to turn red. Both took little time,
and both decide whether these tests are **actually watching** or merely making the numbers look better.

---

## 7. Added 2026-10-24: the blank-page incident (gateway 525)

After the `t` shadowing was fixed, a user reported "a hard refresh still does not open it", with the page
stuck on the `index.html` fallback notice:

```
Script failed to load: https://…/js/app.js?v=d3249663073c&cb=1792833266233
```

### Diagnosis

1. Curling that address directly: **200, 31KB, contents matching local** — the server was fine
2. Probing the 110 modules app.js references one by one: **525** (gateway↔origin TLS handshake failure) and
   `000` (connection failure) appeared
3. Twelve serial attempts all returned 200; **8 concurrent attempts failed one**
4. 40 concurrent requests to the local origin all returned 200; **40 concurrent through the production
   gateway produced one 525** (≈2.5%)

Conclusion: not a code bug but **an intermittent gateway failure**. The code, however, amplified it into
"certain blank page":

| Amplifier | Before the fix | After |
| --- | --- | --- |
| First-screen requests | 25 (4 entry + 20 submodules) | **14** (page modules lazy-loaded) |
| Submodule caching | `no-cache`, revalidated every time | `max-age=60`, zero transfer on refresh |
| Entry caching | `no-cache` | With `?v=` → one year, immutable |
| Failure handling | Show a notice, the user retries | Automatic full-page reload, up to 3 times |

At a 2.5% per-request failure rate, 25 requests fail the whole page with probability **47%**; 14 drops it to
30%; with automatic retry (4 attempts) it falls **below 0.5%**.

Measured (`3%` random failure, 10 rounds): **10/10 opened successfully**.

### Three counter-intuitive implementation details

**① Re-inserting `<script>` does not help.** An ES module failure is remembered by the module map, and the
same specifier is never requested again in this page's lifetime — re-inserting produces the same failure no
matter how often. It has to be a full page navigation (a new page gets a fresh module map).

**② The retry cannot use `location.reload()`.** Reload forces revalidation of every subresource (14
304s still cross the gateway, and can still 525). Instead it **navigates to the same path with `__r=`**:
HTML is `no-store` and is refetched, while subresources hit the cache by `max-age`.

**③ `?v=` was pointless before.** Because `Cache-Control` was `no-cache`, a version number still had to go
back to the origin. More importantly, `?v=` was only on the 4 references written in `index.html`, and
**relative imports in ES submodules do not inherit the query** — the 20 submodules never had a version
number at all.

### New regression cases

`tests/test_ui_smoke.py`:

- `test_static_cache_headers`: the four cache tiers (immutable / 60s / no-store / no-store)
- `test_first_paint_is_lazy`: at most 16 js requests on the first screen, and unvisited page modules are not
  among them
- `test_recovers_from_a_failed_module`: intercept `api.js` once and the page must recover automatically

The last two are what stops a regression: reintroducing static imports raises the request count, and
deleting the automatic retry turns the recovery case red.

---

## Appendix. Test layers and coverage (moved from README.md in 3.3.0)

```bash
python3 -m pytest tests -q                                     # 1,580 passed, 1 skipped, about 15min, browser layers included
python3 -m pytest tests -q --ignore=tests/test_ui_smoke.py \
    --ignore=tests/test_uiux_250.py --ignore=tests/test_uiux_251.py \
    --ignore=tests/test_uiux_252.py --ignore=tests/test_uiux_253.py \
    --ignore=tests/test_uiux_254.py --ignore=tests/test_uiux_255.py \
    --ignore=tests/test_ui_ledger.py                           # no browser layer, about 6min
```

Seven layers of tests, each with one job:

| Layer | Files | What it covers |
| --- | --- | --- |
| Domain / services | most `test_*.py` | Pure logic, state machines, transaction boundaries |
| HTTP API | `test_*_api.py`, `test_api.py` | Dependency injection, `Depends` permissions, status codes, error envelope |
| Migrations | `test_migrations.py` | Version continuity, idempotency, old-database upgrades |
| Model validation | `test_schema*.py` and friends | YAML → object rejection rules |
| Front-end static | `test_frontend_static.py`, `test_i18n.py` | `t` shadowing, dictionary key alignment |
| **Browser smoke** | `test_ui_smoke.py` | **Really opens the page and clicks tabs**, collecting `pageerror` and console errors |
| **UI acceptance (geometry / behaviour)** | `test_uiux_250.py`, `test_uiux_251.py`, `test_uiux_252.py`, `test_uiux_253.py`, `test_uiux_254.py`, `test_uiux_255.py` | What a green backend cannot see: top-bar overflow measured in both languages, contrast, touch targets, stage-dot alignment, card pages scrolled by the page, a run page that does not redraw itself under the reader, a list pager whose Previous really goes back one page, field explanations that stay behind a “?” instead of stacking paragraphs, and a template with no fields whose preview renders instead of taking the page down |

The browser layers were added in 2026-10 after a bug where clicking "Credential types" always blew up
shipped under 665 green tests: the front end had only "dictionary alignment + regex scanning" and **not
a single case ever opened the page**. The geometry layer (2026-11) exists for the same reason one level
up — a layout that overflows or jumps throws no exception either. The root-cause analysis and remaining
gaps are in the earlier sections of this document.

The browser layer depends on `playwright` (`pip install -r requirements-dev.txt && playwright install
chromium`) and skips automatically when it is absent, so it does not hold anyone else up.

Credential coverage: key derivation and rotation, the redaction table, service-layer CRUD / validation /
verify / reveal / rekey, three-level engine binding and log redaction, **zero plaintext in run
directories and the database** (`TestNoPlaintextOnDisk`), and HTTP API behaviour.

Coverage: workflow schema and DAG validation, jinja2 templates and ansible-style arguments, every module
of the built-in executor, the engine state machine and retries, **cancel semantics and not triggering
`on_failure`**, step timeouts, variable isolation between concurrent steps, **gates not holding threads /
lease exclusion / resuming after kill -9 / gate-timeout scanning**, concurrent runs writing to the
database, quotas, **building the current schema from an empty database and idempotent migrations**,
constraints and cascade deletes, the API lifecycle / error envelope / cursor pagination / auth / metrics /
audit / cleanup, **version inference (including unparseable versions)**, **the component model and registry
discovery**, and **the release evidence (env-isolated version suggestions, 409 on duplicate releases, evidence
fields that params cannot override, the evidence surviving run cleanup)**.

Step dependency coverage (`tests/test_step_deps.py`, 27 cases): **`step_layers` layering (empty / single
step / no dependencies / chain / reverse declaration / diamond / duplicate needs / in-layer order)**,
`needs` schema (**unknown step / self-dependency / cycle / scalar form / three `parallel` modes**), **the
default parallel mode** (concurrent timing, `needs` ordering, failure blocking only downstream, skip
propagation, diamond outputs, context seq increasing by layer), **the `parallel: false` escape hatch**
(declaration order, fail-fast cascade, skips not cascading, `needs` still effective when serial), **the
global switch** (`CLEARFLIGHT_STAGE_PARALLEL_DEFAULT=false` falling back, default true), and **equivalence
with the old `parallel: true` behaviour**.

Standard release flow coverage (`tests/test_release_pipeline.py`, 13 cases): **all 5 stages present and in
the right order**, **dependencies forming one chain** (changing any one fails), **the first stage having
no dependency**, `on_failure` being `rollback` and hanging off the main chain, **both component
environments bound to release-pipeline**, `deploy_target` agreeing with `env`, and **the bound workflow
name really existing under examples/**.

Single-step rerun coverage (`tests/test_rerun.py`, 22 cases): **the `dependent_steps` pure function**
(chain / diamond / whole-stage across stages / unrelated stages / never itself / `on_failure` excluded),
**downstream reading the new value** (verified through file contents rather than status fields, since
status alone cannot detect an un-rebuilt context), **the cascading reset going back to pending first**,
**the new context seq winning** (`flat()` seeing the post-rerun value), **a failed rerun skipping
downstream and re-running `on_failure`**, **a successful rerun after a fix clearing the previous
`on_failure` back to skipped**, **refusal cases** (409 for a run that cannot finish / 409 for a cleaned
workspace / 404 for a missing step), and **the API** (`rerun-plan` contents, `rerun` returning 202 and
actually running, 422).

Manual input gate coverage (`tests/test_step_inputs.py` 26 + `tests/test_inputs_api.py` 10 cases):
**schema validation** (field / default / pattern / choice / duplicate key rejection), **`coerce_input_value`
type normalisation** (numbers keeping int, bool spellings, choice allow-lists), **DAO isolation** (same key
in different steps stored separately, resubmission overwriting in place, `flat()` excluding input rows),
**the engine gate** (a step with inputs blocking even under `auto_approve_manual=True`, submission
releasing it, downstream `{{ inputs[...] }}` references, `trigger` rejected), and **the HTTP API**
(`input-forms` / single-step spec / submit / 400 envelope on validation / 404 for an unknown step).

Workflow source and snapshot coverage: `tests/test_workflow_repo.py` (18 cases) covers **syncing at
registration and pinning the rev**, **changing the source only taking effect after an explicit sync**,
subdirectories, **the URL allow-list rejecting `ext::` and leading `-`**, **a failed sync clearing the rev
and writing sync_error**, refusing to sync without a repository, switching the source back to local, the
HTTP registration/sync/snapshot endpoints, and static conventions (`for_application` staying pure, all 6
call sites going through `app_settings`); `tests/test_run_snapshot.py` (7 cases) covers **sha256 being
stored**, the snapshot API, **the input spec and reruns still reading the snapshot after the source
changed**, **a new run taking the new content**, and falling back to the source when the snapshot is
deleted. All of it uses a real git subprocess (no mocks), with repositories on local paths to avoid the
network.

Custom module coverage: `tests/test_modules.py` covers **discovery and metadata (AST
extraction, skipping `_` files, syntax errors / bad docs not blowing up, cache fingerprint invalidation)**,
**the module search path travelling as `-M` rather than `ANSIBLE_LIBRARY` (a custom module still
resolves, and its environment shows neither the variable nor the directory; a caller-set variable
suppresses `-M` so it is never overridden; built-in steps get no `cmdline` at all)**, **the built-in executor running
custom modules (nested dict arguments, check_mode, failure, timeout rc=124, non-JSON output, unknown
module hints including the directories)**, **routing not being disturbed (custom modules not pushed to
local because of nested arguments, LOCAL_FIRST names such as `debug` still overridable)**, **both backends
running end to end plus downstream `register` references**, and the API (list /
detail / reload / 404); `tests/test_sonar_scan.py` (12 cases) covers `clearflight_sonar_scan`'s **pure
functions (command assembly / output parsing / quality-gate decision matrix / token masking)** and
**end to end (wait=false returning a task_id, check_mode not running the scanner, quality gate OK/ERROR
polling a local stub, missing scanner rc=127)**, verifying the report URL can be referenced downstream as
a value-typed artifact and the token never leaks.
