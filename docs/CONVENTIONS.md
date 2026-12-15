# Project notes · ClearFlight

> Conventions for everyone who touches this codebase. Read this before changing anything; do not
> reinvent what is already decided here.

## Language and writing conventions

**English is the only language for anything that lives in this repository. Exactly three things are
exempt, and they are all the product itself rather than documentation about it.**

- **Code** — identifiers, log lines, exception messages, API field names, enum values, audit action
  names, CLI-facing strings: English. No CJK in `.py`, `.js`, `.css`, `.sh`, `.yml` outside the
  locale packs.
- **Comments and docstrings** — English, including YAML comments and shell comments. A comment that
  quotes a UI string quotes the **English source string**, the one passed to `t()`, never the
  localized text a user sees on screen.
- **Documents** — `README.md`, everything under `docs/`, design notes, release notes,
  `docs/CONVENTIONS.md`: English.
- **Commits** — English subject and body. Conventional prefix (`feat:` / `fix:` / `docs:` / `test:`
  / `chore:`), then a one-line summary, then the reasoning.
- **UI copy** — English is the **source** language: a new string is written as `t('English text')`
  and then mapped in both `zh-CN` and `zh-TW`. Never author a string in Chinese and translate it
  back; a missing entry falls through to the English key, which is the intended behaviour.
- **File and directory names** — ASCII English, no CJK and no spaces: `run-detail.png`,
  not a Chinese slug. Renaming a tracked asset is fine; grep for references before you move it and
  move it with `git mv` so history follows.
- **The three exceptions** — Chinese is allowed in exactly these places:
  1. `web/js/i18n/zh-CN.js`, `zh-TW.js`, and the `label` fields of `LOCALES` — they are the product.
  2. `tests/`, **only where the assertion targets those packs**: selecting a menu item by its
     `zh-CN` label, or checking that a run message was translated. A fixture is not exempt.
  3. The bootstrap fallback dictionary in `web/index.html` — it runs before any i18n module has
     loaded, so it carries both languages inline and picks one from `documentElement.lang`.
  Adding Chinese anywhere else is a regression. Verify with:

  ```bash
  git ls-files -z | xargs -0 grep -lP '[\x{4e00}-\x{9fff}]' | grep -v '^web/js/i18n/'
  ```

  It must print only `web/index.html` and those test files.
- **Frozen baseline** — `m0001_initial.py` keeps its comments as shipped; it is checksum-verified.
  Rewording it breaks startup on every deployed database.

Why: the source language and the documentation language had drifted apart, so a reviewer reading
`web/` had to guess which of two vocabularies a comment referred to. One language, one spelling
of every term. The exception list above is deliberately short — if you are about to add to it,
the answer is almost always no.

## No CLI

**This project does not ship a command-line tool, and nothing may be reserved for one.**

- The historical `af <subcommand>` (validate / run / logs / credentials / users / applications /
  modules / db / config …) was removed in 2.2.0. `python -m clearflight` now does exactly one thing:
  **start the web service** (`--host` / `--port`, or `CLEARFLIGHT_HOST` / `CLEARFLIGHT_PORT`).
- Explicitly rejected requirement shapes: "add a CLI command so scripts can call it", "keep the CLI
  and the API in sync", "let the CLI edit credentials too".
- Automation goes through the **HTTP API plus an application client token**
  (`/applications/{id}/clients`, `cfc1.` prefix). Do not introduce a third entry point.
- Design consequence: no branch, parameter, duplicated validation, or compatibility layer that
  exists only "so the CLI can use it too". The interfaces serve the browser and HTTP clients.

Rationale (user decision, 2026-10-28): a CLI turned authentication, configuration, and tenancy into
two designs each, for close to zero benefit — real automation belongs on the API anyway.

## Operations live in the UI, and default to system admin only

Removing the CLI does not remove operations. **Anything that used to be command-line only becomes a
UI page, with permissions narrowed to system admin**:

- Already done: account operations on the Accounts page (`#/accounts`, 2.3.0), with
  `POST/PATCH/DELETE /users` all behind `require_system_admin`; tenant deletion on the Applications
  page ("Delete application", 2.4.0, `DELETE /applications/{id}`, same restriction); cleanup /
  checkpoint / release conventions on the Operations and Release conventions pages; the module
  inventory (`/modules`, 3.3.x), which is the deployment's own code rather than a workflow resource.
- **The operations surface is administrator-only, and the audit log is the one exception** (3.3.0,
  black-box DEF-008/DEF-009). `/system/metrics`, `/system/cleanup/status` and `/system/events/stats`
  require `require_system_admin`; `/system/info` answers everyone (the shell calls it on boot) but
  carries only the boot handshake — build, `backend.effective`, `auth_required`,
  `credential_secret_configured`, `schema_version`, credential writability. The inventory moved to
  `/system/inventory`, also `require_system_admin`: runtime settings, row counts, pool DSN, PID,
  platform, ansible version, local modules, `key_id`. **The boundary is the URL, not a filter**, and
  that is deliberate: the first fix for DEF-008 trimmed `/system/info` inside an `if` and missed the
  whole `backend` block, so a field landed on the wrong side of a line nobody re-read. Adding
  inventory now means adding it to the endpoint that is already closed; `/system/info` must keep one
  shape for every caller (`tests/test_qa330_defects.py` compares the two responses for equality).
  `web/js/pages/ops.js` draws the audit card for everyone and the rest only for administrators, and
  asks for nothing closed otherwise — do not "fix" an empty developer view by opening the endpoints.
- **A DSN is redacted in both shapes**: `redact_url` handles `postgresql://user:pass@host/db` and
  libpq's `user=... password=...` keyword form. The pool keeps whatever `CLEARFLIGHT_DB_URL` was
  written as, and a URL-only redaction let the keyword form through to the ops page.
- An operational action that is "cross-application, edits someone else's data, or bypasses business
  rules" → first ask "should this be system-admin only?". The default answer is **yes**.
- Do not add an endpoint or a command "for scripting convenience"; a UI entry plus a permission
  check is enough.
- The front end blocks it too: an account without the permission does not see the entry (the
  backend still returns 403; the front end just avoids drawing the button).
- Deleting an object always has guard rails: built-in objects (the `default` application, built-in
  roles, yourself) cannot be deleted; with history attached the API returns 409 plus a count, and
  only `?force=true` proceeds; the UI turns that 409 into a second confirmation instead of hiding it.

## Authentication and transport

- Browser sessions use an **HttpOnly cookie** (`clearflight_session`, `SameSite=Lax`, `Secure` over
  HTTPS). JavaScript cannot read the token.
- Machine callers use `Authorization: Bearer` (application client token, `cfc1.`).
- No tokens in `localStorage` any more, and no tokens in the URL (`?session=` is gone).
- A fronting gateway may rewrite `Authorization` (observed: it substitutes the platform JWT), so the
  browser path cannot depend on that header.
- "Who is this" is resolved **once**: the middleware stores the parsed token in
  `request.state.session_token`, and logout / password change revoke by that value. **Do not
  re-guess it from the request headers** — BB-14 in 2.1.4 guessed wrong and logout became a no-op.
- The login response **does not return the plaintext token** by default: the session lives only in
  the cookie. Non-browser clients (curl / CI / the test suite) that need it in `Authorization` send
  `X-ClearFlight-Return-Token: 1`. Never hand the token back to the browser — that makes HttpOnly
  pointless.
- CSRF is **double submit**: login also sets `clearflight_csrf` (not HttpOnly, the page must read it),
  and write requests send `X-ClearFlight-CSRF` with that value. The constant `X-ClearFlight-CSRF: 1`
  survives only for old clients, controlled by `security.csrf_legacy_constant`; new code always
  uses the cookie value.
- Response headers: `nosniff` + `X-Frame-Options` + a CSP containing only
  `frame-ancestors/base-uri/object-src/form-action`. **Do not add `script-src` / `style-src`** — the
  SPA uses inline scripts and adding either turns the page blank.
- `frame_ancestors` **does not accept wildcards**: `*` / `http:` / `https:` are dropped by
  `csp_frame_ancestors()`. `'self' *` looks like "self only", but browsers execute it as `*`, i.e.
  no clickjacking protection at all (that is how 2.3.0 shipped). To relax it, write concrete hosts.
- CORS is **off by default** (`security.cors_origins` empty means no CORS headers). Do not fall back
  to `allow_origins=["*"]`: the earlier version echoed `*` and reflected `Origin` whenever no
  operations token was configured — one `allow_credentials` away from cross-site reads. A preflight
  from an unregistered origin returns 204 without `Access-Control-Allow-Origin` (not 400; logs and
  black-box tests read a 400 as a broken endpoint).
- Audit is **one row per request**: when the handler already wrote a semantic action (`user.create`
  and friends), the middleware does not add `METHOD /path` on top. New routes keep writing semantic
  audit entries.

## UI review gate (since 2.5.0, tightened in 2.5.1)

Layout problems throw no exception; a fully green backend can still draw a button outside the
viewport. After touching `web/`, in addition to the smoke test, run
`pytest tests/test_uiux_250.py tests/test_uiux_251.py tests/test_uiux_252.py tests/test_uiux_253.py tests/test_uiux_254.py tests/test_uiux_255.py tests/test_uiux_256.py tests/test_uiux_257.py` (real browser, real rendering):

- **The top bar must not overflow, and that is measured**: `fitTopbar()` compares the right edge of
  the last control on the right with the padding box. **Do not express "does it fit" with a
  breakpoint again** — 2.5.0's `1000px` fitted Chinese but overflowed by 36px in English. A new
  top-bar control ships both an inline and a "⋯" DOM, switched by `is-cramped`; do not rebuild
  nodes. The assertion covers 19 widths from 360 to 1200 in both languages, with ≤0.5px overflow.
- **The drawer scrolls to the last nav item at 390×667** (the drawer is its own scroll container,
  height in `dvh`).
- **Body / secondary text ≥4.5:1 (large text ≥3:1)**, colours only from `tokens.css`, never
  hard-coded.
- **Every truncated string carries a `title`** (`polish.js` fills them in for all leaf nodes; do not
  disable it, and do not dodge it with `data-no-title`).
- **No full English sentences in the Chinese UI**: sentences generated by the backend (run verdicts,
  stage messages, cron descriptions) are translated in the front end (`runMessage` /
  `cron-text.js`), while API fields stay English. Failure details are shown verbatim — do not
  "helpfully summarise" them.
- **Stat cards hold numbers only**: status/role goes in `StatCard({ badge })`; `text: true` is
  deprecated (2.5.0's "smaller font" still put words where the number belongs, and the retest
  counted it as unfixed).
- **A page may not rebuild itself on a timer** (3.3.0): the run detail page used to call `paint()` on
  every four-second poll and every step event, which replaced the tab body — an open stage snapped
  shut, the console was re-created (every line re-rendered, scroll lost), and a `run` event without
  its stages flashed "no stages yet". Open state lives in a map the page owns; a redraw happens only
  when `renderKey()` changed, keeps the console node and its offset, and patches counts in place.
  `test_uiux_252.py` guards all three.
- **A pager keeps the cursors it has visited** (3.3.0): the three list pages kept one cursor — the one
  that opens the *next* page — and implemented "Previous" by clearing it, and an empty cursor means
  page 1, so from page 3 a reader landed on page 1 and page 2 was unreachable. The state lives in
  `web/js/pagination.js` (a stack, a page number, a rows-per-page size, an in-flight guard, and
  `page` / `size` in the URL); a page passes its own fetch and never re-implements the stack, and
  the buttons go dead on the click, not on the answer — two clicks in flight used to send the same
  cursor twice. `test_uiux_253.py` drives all of it on 41 rows.
- **A field explanation is a "?" beside the name, not a line under the control** (3.3.0): use
  `FieldHint(text)` from `components.js` inside the label, never a new `.field__hint` paragraph.
  Hover, keyboard focus or a tap opens it; the bubble is `position: fixed` because an
  absolutely-positioned tip is clipped by the modal body's scroll box, and it flips side / drops
  below at phone width rather than running off screen. Keep what is *not* an explanation visible:
  loading and empty states, validation errors, a link that starts a task, and whole-dialog notes.
  `test_uiux_254.py` guards the resting form (no paragraphs), the bubble geometry at 1280 and the
  tap-to-pin behaviour at 390.
- **A builder that feeds `h(...)` returns a list, always** (3.3.0): `SchemaForm`'s `body()` returned a
  single node for a template with no fields and an array otherwise, and the caller spread it — so
  "new template, preview" threw `Spread syntax requires ...iterable` and blanked the editor behind an
  error toast (black-box DEF-006). One shape per function: `return [node]` for the degenerate case.
  The preview pane also catches a throw and prints it in place — it draws a schema somebody is still
  editing, and losing their unsaved fields to a rendering bug is the worse failure.
  `test_uiux_255.py` creates a template through the dialog, previews it empty, and previews a filled
  one so "fixed" cannot mean "draws nothing".

- **A menu offers only what the reader may do** (3.3.0): every application card drew the same "⋯"
  for everyone, and a developer's Members / Workflow source / Sync repository / Rotate secret each
  answered 403. The front end mirrors the backend rule (`check_app_admin`: application admin,
  operator token, or system administrator) instead of drawing first and failing later, and when
  nothing survives the menu is not drawn — a "⋯" that opens onto only failures reads as a broken
  page. The exception is a client-side credential: "Local secret" is the browser's own key and
  stays available whenever the application has a secret to enter. `test_uiux_256.py` checks both
  directions, because "fixed" must not mean "removed for everyone".
- **A pager belongs to its table, so it aligns with it** (3.3.0): `.pager` is flush right — the
  strip's right edge is the table's right edge — not centred under a left-aligned table. Rows per
  page starts at 10 (`PAGE_SIZES` in `pagination.js`, the same list `Pager` renders by default;
  never restate the numbers in a page), the default stays 20, and the choice must reach the request
  (`limit=`), not just the label.
- **A page that reports on system-level state does not offer buttons to change it** (3.3.0): the
  modules page printed the scanned directories and a Rescan button; modules are dropped into
  `modules/` by whoever maintains the deployment, and the listing already invalidates its cache on
  each file's mtime+size, so the button had nothing behind it and the path was deployment detail
  (trimmed from the settings for non-operators, which is why it could read "(not configured)" on a
  configured instance). **Then it went one step further**: that page *is* a system-level inventory,
  so `/modules`, `/modules/{name}` and `/modules/reload` require `require_system_admin`, and
  `navGroups()` draws the entry only for a system administrator. Everybody else uses a module by
  name in a workflow (`module: <name>`) — the engine reads the registry directly, so a developer's
  run is unaffected; what is closed is the ability to browse the deployment's own code, including
  each file's source. Do not "restore" a read-only view for developers: the page has no action for
  them, and "see how the deployment is put together" is not a workflow-authoring need.
- **Every nav entry carries an icon** (3.3.0): `navIcon()` falls back to an empty `<span>`, which
  keeps the labels aligned and leaves a hole in the column, so a missing key is invisible to the eye
  until half the menu has no drawing. Adding an entry to `navGroups()` means adding it to `ICONS` on
  the same 24×24 grid at 1.6 stroke; neighbours sharing an outline are told apart by what is inside.
  `test_uiux_256.py` asserts all fourteen.

A few more that keep coming back: wide tables use `table--sticky-actions` for the action column,
overflowing tables go inside `.table-wrap`, high-frequency icon buttons on mobile are ≥44×44, and
skeletons mimic the target layout (tables draw a table, cards draw cards).

- **Content width is two-tier, and the wider tier is earned**: `.app__content` caps at
  `--content-max` (1400px). A page opts into `--content-max-wide` (1920px) by joining `WIDE_PAGES` in
  `app.js`, and only when extra pixels become information — the release evidence table's seventeen columns
  scrolled sideways at 1920 while ~250px of air sat unused on each side. Every route except the
  release-policy form now joins that tier: lists and dashboards widen their tables and cards add
  columns, including the component registry in both views and the operations/audit page (whose
  table also fills the height left in the window). **Do not raise the global default to fix "there
  is white space at the sides"**: measured at 2560, a full-width application card is a 2288px strip
  with its title at one edge and its buttons at the other, and the run feed pushes each duration to
  the far right. `tests/test_uiux_251.py::test_every_page_takes_the_window_except_the_form_that_should_not`
  measures both directions, so widening the control form or shrinking a page below the wide tier
  turns that case red.
- **A list that outgrows the window scrolls inside itself, not the page** (3.2.4): mark the one box
  per page with `data-fill="1"` and `polish.js` sizes it to the height left under the filters
  (measured, because that height depends on tabs and stat cards — never a `calc()` guess). The page
  then does not scroll, `th` stays pinned by `position: sticky` inside the box, and whatever follows
  (a pager) is reserved so it stays on screen. Tables only: a card grid or the run feed is read by
  scrolling the page, and a nested scroll box there traps the wheel under the pointer. Guarded by
  `tests/test_uiux_251.py::test_a_long_table_takes_the_height_left_under_the_filters`.
- **A page may widen itself per view, but it may not import the shell** (3.2.3): page modules are
  lazily imported *by* the shell, so a page must **not** `import { ... } from '../app.js'` to reach
  a helper — that import closes the cycle. The failure is silent and confusing — the shell renders,
  `navigate()` sets the title, and the content area stays empty with no console error. `depends on`
  runs one way: page → `dom.js` / `store.js` / `api.js`, never page → `app.js`. The component page
  now simply joins `WIDE_PAGES`; if a future page needs a tier per view it can toggle
  `app__content--wide` on its own root, as `pages/components.js` used to do.

- **Bulk selection must update state and DOM together** (2.18.1): the header "select all" mutates the
  `selected` Set, but the row `<input type=checkbox>` `checked` property does not follow on its own —
  toggling only the `is-selected` class leaves the bulk bar saying "6 selected" while no row looks
  checked. The component list (`pages/components.js`) and the release evidence table (`pages/releases.js`)
  each carry a `syncSelection()`; changing one means changing the other. The select-all cases in
  `tests/test_ui_component_labels.py` / `test_ui_release_labels.py` guard this.

## Other standing conventions

- **A component has exactly one entry point: the database** (3.1.0). `components/*.yml` is
  **not** scanned and no write is mirrored back to it. Do not reintroduce a "drop a file in and
  press Rescan" path, a `file_state`, or a per-application component directory: the dual-write
  made "what does releasing this component run" depend on which side had been touched last, and
  the `synced` / `pending` / `detached` state machine existed only to describe a copy nobody read.
  `GET /components/{name}/yaml` is an **export** (text only, never read back). The repository ships
  **no** example components and, since 3.4.3, no directory to drop them in either: `COMPONENTS_DIR`
  went away together with the example installer. Do not reintroduce one — a component is created
  through the UI or the API, and `examples/` is reference material that nothing reads at runtime. The retired
  `file_path` / `file_sig` / `file_state` columns stay in the frozen `m0001_initial.py` and must
  not be written again.
- **A component template describes metadata and nothing else** (3.2.0): `component_templates`
  holds an ordered field list, `components.template_id` points at one, values sit in
  `components.custom_json`. A template **must never** decide which pipelines a release runs, change
  the release standard, or gate a release: `required` is enforced when a component is **saved** and
  nowhere else, and an empty required value is a chip on the card (`custom_issues`). The rule that
  makes edits safe is in one place — `diff_fields` / `_blocking` / `check` in
  `services/component_templates.py`: removing a field or changing its type is only allowed with
  `force=true`, a removed key keeps its value in `custom_json`, a retyped one is cleared. Do not
  add a "rename a key" path (the value cannot follow) and do not version templates: the component
  form and the template form must render from the **same** schema, and a purely descriptive field
  does not earn an "upgrade this component" step. Field labels are user data — never put them in
  the i18n dictionaries. **YAML is a transport for that schema, not a second definition**
  (3.3.0): `render_yaml` writes the row, `parse_yaml` reads the text, and the write goes through
  `create` / `update` — do not add a file watch, a "sync from a directory", or a second validator
  for the import path. The import is a schema edit, so it hits the same `force` rule as the
  editor; a replace keeps the template's `name`, because the name is an id. **Every YAML
  type check is recursive where the value is** (3.3.0 review): `json` accepts a mapping or a
  list without looking inside, so `default: {when: 2024-11-14}` reached `json.dumps` and
  answered 500 — a nested value is walked to its leaves (`_json_native`), and a document
  nested past the composer's stack is caught as `RecursionError`, never as a 500. Catching
  `YAMLError` rather than `Exception` is what keeps those two apart.
- **Release evidence is a projection, never a store** (3.3.0): `ledger_templates` holds only the schema
  (ordered sections + fields, `UNIQUE(application_id, workflow)`); every value is resolved on read
  from `runs` / `run_contexts` / `artifacts` / `step_reports` by
  `services/ledger_templates.py:_render`. Do not add a `run_ledgers` table, a "freeze this evidence"
  button, or a cached value column — the whole feature is defensible only while "editing the
  template changes every run" stays true. `workflow` is `NOT NULL` + `CHECK (workflow <> '')`: there
  is **no application-level fallback template and no field merging**, so a pipeline without a
  template has no tab and `GET /runs/{id}/ledger` answers `200 {"template": null}` rather than 404.
  Seven sources, no expression language: `run` reads a **whitelist** (`RUN_FIELDS`) plus
  `params.<key>`, never `getattr` on the row; `source: report` copies a producer's value or light and
  never grades anything; `artifact` reads metadata only and never a file body. Artifact globs match
  both the full `rel_path` and the path minus its collection prefix, because the stored path starts
  with the stage name. The editor's preview goes through the **same** `validate_schema` + `_render`
  on the server — a JavaScript re-implementation would disagree on glob and `seq` semantics, and it
  would disagree silently. **YAML is a transport for that schema, not a second definition**
  (3.3.0): `export_yaml` renders the row and `import_yaml` parses the text, but the write goes
  through `create` / `update` — do not add a file watch, a "sync from a directory", or a second
  validator for the import path. Rejecting YAML types instead of coercing them is the point of
  `parse_yaml`'s `_text_fields`: an unquoted `ref: true` would otherwise become the string `"True"`.
- **A name that becomes a path is a plain identifier** (3.2.1): a `Stage.name` is the artifact
  directory, and a `Step.name` is half of every `stage/step` key (policy rules, audit lines, API
  paths, the script workspace). Both go through `schema.py:_plain_identifier`; 3.2.0 shipped the
  stage half only, so `steps: [{name: ../../pwn}]` still reported `valid: true` while its stage
  sibling was refused. A new name field that ends up in a path or a composite key calls that
  function — it does not grow its own copy of the check. `display` is free-form and never a path.
- **The browser-storage sweep matches key shape, never a list of old names** (3.2.1): `web/js/store.js`
  sweeps `localStorage` and `sessionStorage` for any key ending in `.ui.prefs` / `.appSecrets` that
  sits outside the current namespace. Enumerating old product names is what missed the middle
  generation — four releases of plaintext access keys stayed on disk because 2.9.3 swept one name
  and 3.0.0 swept the other. A future rename therefore needs no edit here, and shipping code spells
  out no obsolete name (only `tests/test_ui_smoke.py` seeds real ones as fixtures). The strip still
  touches secret fields only: theme / applicationId under a stale key must survive.
- **There is exactly one copy of the label rules** (2.18.0): `clean_labels` / `merge_labels` /
  `MAX_LABELS` / `MAX_LABEL_LEN` / `MAX_BATCH` in `clearflight/services/labels.py`, shared by
  component labels (`components.tags_json`) and release-evidence labels (`releases.tags_json`); the
  front-end parser is `web/js/components.js: parseLabels`. 2.17.0 had the same rules inside the
  component service, and 2.18.0 merged them on extraction — do not copy a second set "per domain";
  the `#tag` of both pages must be recognised by the same search box.
- **There is exactly one bulk-label dialog** (2.19.0): `web/js/label-dialog.js` handles both "add"
  and "remove"; the two pages only pass `targets` / `suggestions` / `submit` / `onDone`. A new
  direction (renaming, say) changes this file, not a copy pasted into a page. Candidates for the
  remove direction must be **labels the selected objects actually carry**, annotated with "N/M
  have it" — the API silently skips objects without the label, and failing to say so in advance
  reads as a bug.
- **Changing the repository URL must re-point origin** (2.20.0): `workflow_sync._checkout()` reuses
  its checkout directory across syncs, and the old version only ran `git fetch` against the existing
  origin — so after the first clone, "save and sync" against a new repository kept pulling the old
  URL and still returned 200. Every sync now runs `git remote set-url origin <repo>` first;
  `tests/test_workflow_repo.py::test_changing_the_repository_is_actually_followed` guards it.
- **The SCM credential field is a selector, not a text input** (2.20.0): it wants the name of an
  `scm` credential **in the current application**, not a plaintext token. The dialog loads it for
  the card's application (`api.credentials(..., { appId: a.id })`; `request()`'s `appId` overrides
  `X-Application-ID` for that one request only — do not promote it to global state). Sync requests
  must not use the default 20-second timeout (the backend git limit is 300 seconds), and a non-empty
  `workflow_sync_error` must not toast success.
- **A credential cannot be referenced by name at registration time** (2.21.0): `_normalize_source`
  runs **before the application exists**, and the new application owns no credentials yet, so
  registration accepts only `scm_token` (the server creates the `scm` credential → binds it →
  then syncs; the order cannot be inverted or the first sync fails and reports a git error).
  `scm_credential` only makes sense when changing the source **afterwards**; a token-shaped
  value on the registration path is treated as a token, a real name returns 400 pointing at
  `scm_token`.
- **Stage decisions live only in `clearflight/outcomes.py`** (2.16.4): `on_failure` not running,
  dependencies on `failed/canceled/skipped` blocking, cancel taking priority, step statuses folding
  into a stage status — all pure functions. The five call sites in `engine.py` (`_advance_stages` /
  `_advance_stage` / `_settle_stage` / `_finish` / `_rerun`) must **not** grow their own if-else
  chains again; two copies already diverged once (rerun was missing the `timed_out` branch). Change
  the rules in `outcomes.py` plus the table in `tests/test_outcomes.py`.
- **The tests need a PostgreSQL server** (SQLite was removed in 2.15): `tests/_pg.py` connects to
  `postgresql://clearflight:clearflight@127.0.0.1:5432/postgres` by default (the role needs
  `CREATEDB`), creates a temporary database per test process/case, and drops it on exit. Point
  `CLEARFLIGHT_TEST_ADMIN_URL` at another cluster, or `CLEARFLIGHT_TEST_DB_URL` at an existing
  database (CI service container). Always write `%s` placeholders (there is no adapter layer);
  **write `LIKE` as `ILIKE`** (PostgreSQL is case-sensitive, SQLite was not); a literal `%` inside
  SQL text is `%%` (a `%` in a parameter value is not); there is no `rowid`, so add an identity
  column when order matters (`runs.seq` / `releases.seq` exist for this).
- After changing Python you must run `pytest tests -q --ignore=tests/test_ui_smoke.py` and
  `pytest tests/test_ui_smoke.py`; touching `web/` also requires
  `pytest tests/test_uiux_250.py tests/test_uiux_251.py tests/test_uiux_252.py tests/test_uiux_253.py tests/test_uiux_254.py tests/test_uiux_255.py`.
  Touching the component pages, the
  template pages or `web/js/schema-form.js` additionally requires
  `pytest tests/test_ui_component_templates.py` (it drives a real browser through the template
  editor, the component dialog and the card). Touching the evidence pages requires
  `pytest tests/test_ui_ledger.py` (it drives the run detail tab and the evidence editor).
- Front-end copy has English as its source language; `zh-CN` / `zh-TW` are mappings only. A new
  `t('...')` needs both dictionaries in the same commit (a test guards it).
- **Module policy settings must be forwarded by the backend**: custom modules are subprocesses, and
  `_sandbox_env` only passes a whitelisted env (`AF_*` is stripped), so "adding a field to settings"
  never reaches the module by itself. Adding a policy (e.g. `py_script_allowed_hosts`) means changing
  both `clearflight/backend_local.py:_sandbox_env` and `clearflight/backend_ansible.py:_envvars`;
  otherwise the module always sees an empty value — which presents as "the config is right but it
  keeps refusing".
- **Never `import ansible` in-process**. `ansible-core` is GPL-3.0-or-later and we use it as a
  **separate program** (`ansible-playbook`) launched through `ansible-runner` (Apache-2.0).
  Availability probing always uses `importlib.util.find_spec("ansible")` — it resolves the package
  without executing it. Going back to `import ansible` turns "not a derivative work" from obvious
  into something that needs arguing; `tests/test_modules.py:TestBackendProbe` guards this. Same
  reasoning: `from ansible.module_utils.basic import AnsibleModule` inside `modules/` is allowed,
  because that code is **BSD-2-Clause** (ansible-core licenses it that way specifically for
  third-party modules) and does not propagate the GPL.
- Licensing and third-party notices are two files, `LICENSE` (Apache-2.0) and `NOTICE`. When adding a
  runtime dependency, **update the NOTICE table** (component / version tested / licence / usage),
  especially for GPL-family dependencies — whether something is "linked in" is a design decision,
  not a detail.
- Capabilities that **execute someone else's code** (`clearflight_python_script`) are **off** by
  default: an empty source allow-list means refuse everything, unpinned refs are refused, and the
  network is off. Do not tune the defaults for "works out of the box"; a clear configuration hint is
  better than a quiet yes.
- **Programmable steps have a fixed contract**: the module declares `x-clearflight-context: true` in
  its `DOCUMENTATION`, and only then does the engine write `<run_dir>/script-context/<step>/`
  (`clearflight/script_context.py`). The SDK / launcher / audit guard live in `clearflight/runtime/`,
  and their launch arguments (`CLEARFLIGHT_CONTEXT_FILE` / `CLEARFLIGHT_GUARD_POLICY` /
  `CLEARFLIGHT_RESULT_FILE` / `CLEARFLIGHT_CREDENTIALS_FILE`) are assembled by
  `modules/clearflight_python_script.py`. To let a script read one more field, change `build_payload`
  *and* `_clearflight_sdk.py` — do not open a second channel inside the module (that channel would be
  neither redacted nor covered by tests).
- **Credentials may only come from a step's `credentials:`**: `resolved.cred` is exactly the fields
  this step declared. Do not add an entry point that "reads any credential by name" — that hands the
  credential store to the script. Plaintext is allowed only in a short-lived 0600 file (the module
  deletes it after reading; the script gets a per-launch copy that the SDK unlinks before user code
  runs), and it must already be in the redaction registry. No plaintext in `env:`, argv, or
  `context.json`.
- Database schema: `m0001_initial.py` is a **frozen baseline** (PostgreSQL dialect; every 2.15.x
  database was created by it) and **must not be edited** — the checksum will not match and deployed
  databases refuse to start. Since 2.15.2 the product runs in production, so every schema change is
  a new `m0002+`: **incremental and idempotent** DDL only (`ADD COLUMN IF NOT EXISTS` /
  `CREATE INDEX IF NOT EXISTS`), applied automatically by `schema_migrations` at startup, upgrading
  old databases in place without losing rows. Only changes that cannot be expressed incrementally
  (rename / retype / drop a column) need "edit the baseline + rebuild", and those must document the
  upgrade steps in `docs/UPGRADE.md`. See `docs/UPGRADE.md`.
- **There is only one name: `clearflight`**. Product name, Python package, environment-variable
  prefix, cookie, token prefix, module ID, credential template namespace, script SDK — all of it.
  The product was `ansible-flow` until 2.8.1, `lockflight` from 2.8.1 to 2.21.0, and `clearflight`
  from 3.0.0; each rename was a clean break, and no alias survives it. Do not introduce
  abbreviation aliases:
  - environment variables are always `CLEARFLIGHT_*`; `HOST` / `PORT` are still honoured as a PaaS
    fallback;
  - scripts do `import clearflight`, injected into `sys.modules["clearflight"]` by `launcher.py` from
    `runtime/_clearflight_sdk.py`;
  - the module ID is the filename: `modules/clearflight_python_script.py` → `module:
    clearflight_python_script`;
  - credential templates are `{{ clearflight.filename.<key> }}`; `{{ tower.* }}` is the AWX
    compatibility alias, and there is no other namespace.
  **`ansible-flow` / `Ansible Flow` / `AF_` / `af_session` / `afc1.` / `{{ af.` and
  `lockflight` / `LockFlight` / `LOCKFLIGHT_` / `lfc1.` must not appear anywhere outside
  `docs/UPGRADE.md`** (that file keeps the history it documents). `tests/test_naming.py` scans the
  tree for all of them and fails.
- **Do not hard-code the package name in the service's own protection paths** —
  `clearflight/script_context.py` derives it with `Path(__file__).parent.name`. The 2.8.1 version
  hard-coded `"af"`, so the rename silently disarmed it (`root/"af"` did not exist → skipped →
  no error).
- **The platform-reserved prefix is `CLEARFLIGHT_`** (`core/child_env.py:RESERVED_PREFIX`). Reverting
  to `AF_` or weakening it leaks service configuration such as `CLEARFLIGHT_SECRET_KEY` into step
  subprocesses. `_sandbox_env`'s explicit injection happens after the strip; the order cannot change.
- **The step environment policy is one list, applied by both backends** (`core/child_env.py`). The
  local backend can simply not copy; ansible-runner cannot — it seeds `config.env` from
  `os.environ.copy()`. So `backend_ansible._start` calls `init_runner()`, **replaces**
  `runner.config.env`, and only then runs: `ansible_runner.run()` has no hook for that, and merging
  `envvars` on top of the inherited copy is what leaked `CLEARFLIGHT_DB_URL` (DEF-011). A new backend
  must use `inherited_environment()` too; hand-rolling a second allowlist will drift.
- **Dropping privileges must set the supplementary groups too**: `subprocess`'s `user=` only changes
  the uid, and the child still inherits the parent's supplementary groups. Putting
  `clearflight-runner` in the `docker` group is useless — the service process is not in that group, so
  the socket still returns 600. `ExecContext.demote_kwargs()` rebuilds the group list with
  `os.getgrouplist()` (equivalent to `su -` / `sudo`); this is the prerequisite for steps that rely
  on group-based authorisation (docker / libvirt / `disk`). Do not remove it.
- **The credential preflight also needs the application_id**: credentials are isolated per
  application, and a default-constructed `CredentialService` is an instance of the `default`
  application. `Engine._preflight_credentials` must pass the run's application, otherwise starting a
  run in any other application reports "Credential not found" while the same run finds the
  credential perfectly well when it actually binds it — two contradictory conclusions.
- **A credential belongs either to the application or to one person** (3.3.x): `credentials`
  carries `owner_type` / `owner_id`, and a personal row has an **empty** `application_id` — a Jira
  token is Alice's, not the tenant's, so an application-scoped query must not be able to reach it
  even if its filter were wrong. `repositories/credentials.py: Scope` is the only way to say which
  rows a query sees, and the read methods take it **keyword-only with no default**: a forgotten
  scope is a `TypeError`, not a silent read of somebody else's token. Do not add a second table
  "for clarity" — types, injectors, encryption, redaction and `cred` are one machine, and a copy
  means every invariant has two places to drift.
- **There is no fallback from a personal credential to the service account.** A run resolves
  `user_credentials:` against its initiator (`runs.actor_id`: the session user, or a schedule's
  `owner_user_id`); a token / CLI run has no user identity and is **refused** before the first
  step. The first fix here will look like "just use the app credential when the person has none",
  and it would silently record a person's action under a robot's name — the one thing the feature
  exists to prevent. A name may not appear under both `credentials` and `user_credentials`, at any
  level; that is a validation error in `schema.py`, not a precedence rule.
- **A personal credential is named after its type; that name is the contract.** `user_credentials:`
  is shared by the workflow author and everyone who may run it, so a row cannot carry a per-person
  name: `POST /me/credentials` ignores the body's `name`, the stored name is `type_name`, and a
  second POST for the same type replaces the token (200) instead of adding a sibling (201). Do not
  "helpfully" accept a name again — one row called `my-jira-token` makes the workflow work for
  exactly one person and fail for everyone else, which is the coordination problem this removes.
- **An administrator can delete a personal credential, never read one.** `DELETE
  /credentials/users/{username}/{name}` is deliberately delete-only, and there is still no reveal
  route anywhere. "Take the token away" (offboarding, a leak) and "see the token" are different
  powers; do not add the second one as a convenience.
- **A schedule runs as its creator** (`schedules.owner_user_id`, shown as "Runs as …"). When that
  person is deleted, disabled, or removed from the application, the schedule is paused with the
  reason on the row — do not let it keep firing as nobody, and do not fall back to the app's
  service account.
- **The Run dialog's personal-credential check is a convenience, not the boundary.** It calls
  `/me/credentials/status` to name what is missing before Start; the engine's preflight is what
  enforces it. Never make the UI check the only check, and never let a failed status lookup block
  a start.
- **Templates render inside shell comments too**: lines starting with `#` in a `cmd: |` block still
  go through Jinja, and `{{ some_var }}` there raises `Undefined variable` before the step runs
  (it surfaces as "crashed", with no stdout/stderr). Do not put templates in comments.
