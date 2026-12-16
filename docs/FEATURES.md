# Feature inventory (v1.0.0-beta · 2026-11-25)

> The canonical feature list for this repository. [`README.md`](../README.md) is the landing page and
> links here; the narrative reference material lives in the themed documents under `docs/`.
>
> **Version numbering**: rows carry the version that introduced them. Numbers up to `3.4.4` are the
> pre-release series; `1.0.0-beta` is the first public release and equals the state of `3.4.4`
> (renumbered, no code or schema change). See the top of [`UPGRADE.md`](UPGRADE.md).
>
> Purpose: a working checklist for incremental improvement and bug hunting.
>
> **Status**: ✅ implemented and covered by tests · ⚠️ implemented, with boundaries/coverage still to confirm · ⛔ not implemented or a known gap
>
> The path after each item is the entry point, so work can start directly. The checkboxes are for "touched / verified this round".

---

## 0. One-page overview

| Area | Main capability | Status | Worth watching |
| --- | --- | --- | --- |
| Identity and tenancy | Registration / login / application roles / member management / access key | ✅ | Anonymous mode: an exposed instance is admin until an account exists (A4) |
| Components and releases | Component registry, multi-pipeline binding, release evidence, per-application component templates (custom fields) | ✅ ⚠️ | Version suggestions, filtering by custom field (P1) |
| Workflow and engine | DAG, when, retries, timeout, parallelism, rerun | ✅ | Snapshot boundaries, concurrent merges |
| Runs and observability | List / detail / SSE logs / artifacts / context / metrics / **release evidence** | ✅ | Silent front-end failures |
| Manual gates | step.inputs, blocking, form submission, timeouts | ✅ | Rerun semantics after a form |
| Credentials and keys | Types / instances / encryption / referencing / rotation / personal (per-user) tokens | ✅ ⚠️ | Compatibility path for key rotation; authoring workflows is a trust boundary (see docs/credentials.md) |
| Extensibility | Custom modules, notifications, examples, git repository sync | ✅ | Notification retries, sync-failure reporting |
| Operations | Health checks, cleanup, checkpoint, log rotation, cron schedules | ✅ ⛔ | Backup/restore (pg_dump only), artifact storage across instances |
| Front end | Zero-build, three languages, light/dark, responsive, a wide tier for tables, card lists that scroll with the page | ✅ | Key drift, accessibility details |
| Engineering | 1,581 cases, 7 migrations | ✅ | No pre-commit hook; CI runs flake8 and the suite |

---

## 1. Identity, roles, and tenancy

**Model**: users are global accounts; roles hang off `application_members(application_id, user_id, role)`.

| # | Feature | Status | Entry point |
| --- | --- | --- | --- |
| 1.1 | Self-service registration (create account + join `default` + sign in) | ✅ | `clearflight/services/users.py: register()` |
| 1.2 | The first registrant becomes the `default` admin, the rest developers | ✅ | Same |
| 1.3 | Login / logout / sessions (7 days, only a sha256 stored) | ✅ | `clearflight/services/users.py: login/resolve/logout` |
| 1.4 | Changing your own password (revokes every session) | ✅ | `clearflight/api/routers/users.py: /auth/password` |
| 1.5 | Application member list / add / change role / remove | ✅ | `clearflight/api/routers/applications.py: /{app_id}/members` |
| 1.5a | Application API clients: client_id / client_secret (generated with the application; several clients, rotation, revocation) | ✅ | `clearflight/services/clients.py`, `POST /auth/client-token` |
| 1.5b | Client tokens: stateless HMAC, valid 1 hour; revocation is immediate; 403 across applications | ✅ | `clearflight/core/client_token.py` |
| 1.6 | Only **already registered** users can be invited (no password setting on their behalf) | ✅ | `clearflight/services/users.py: add_member()` |
| 1.7 | Creating an application (admin of any application), the creator becomes its admin | ✅ | `clearflight/api/routers/applications.py: create_application` |
| 1.8 | Application access key: set / rotate / clear | ✅ | `clearflight/api/routers/applications.py: /{app_id}/secret` |
| 1.9 | Tenant boundary: non-members get 403 (same code as "application does not exist", to prevent enumeration) | ✅ | `clearflight/api/app.py: _check_tenant` |
| 1.10 | Zero-configuration anonymous mode (site-wide admin on an empty database) | ✅ | `clearflight/api/app.py: _resolve_identity` |
| 1.11 | Operations token (`CLEARFLIGHT_AUTH_TOKEN`, cross-tenant) | ✅ | Same |
| 1.12 | Tolerating an unknown Bearer injected by a proxy (treated as not signed in) | ✅ | Same |
| 1.13 | Global user directory (for picking people when inviting, admin-readable only) | ✅ | `clearflight/api/routers/users.py: GET /users` |
| 1.14 | Every application keeps at least one admin; you cannot remove yourself | ✅ | `clearflight/services/users.py: update_member/remove_member` |
| 1.16 | Password complexity (length ≥ 8, rejecting weak/all-digit/repeated/username-containing passwords) | ✅ | `_check_password()` |
| 1.17 | Login rate limiting: 60/min per IP + 10/min per IP+username | ✅ | `clearflight/api/deps.py: rate_limit_login` |
| 1.18 | `X-Forwarded-For` support (first hop only with `CLEARFLIGHT_TRUST_PROXY=1`, off by default against forgery) | ✅ | `clearflight/api/deps.py: client_key` |
| 1.19 | The audit actor is the real signed-in identity (a forged `X-af-actor` is ignored) | ✅ | `clearflight/api/app.py: _audit` |
| 1.20 | System admin (`users.is_system_admin`): granted to the first registrant, promotable/demotable | ✅ | `clearflight/services/users.py: set_system_admin` |
| 1.21 | System admins pass through applications (without a membership row), but cannot demote themselves or the last one | ✅ | `clearflight/core/security.py: skips_tenant`, `clearflight/api/deps.py: require_system_admin` |
| 1.22 | Account operations: create / reset password / disable / delete (**system admin**) | ✅ | `clearflight/api/routers/users.py: POST/PATCH/DELETE /users` |
| 1.23 | Logout revokes **the session this request used** (works even when a gateway rewrites `Authorization`) | ✅ | `clearflight/api/app.py` (records `state.session_token`), `/auth/logout` |
| 1.24 | Security response headers: nosniff / X-Frame-Options / CSP `frame-ancestors` | ✅ | `clearflight/api/app.py: send_with_header`, `security.frame_ancestors` |
| 1.25 | `frame-ancestors` drops `*` and bare schemes (`'self' *` means no protection) | ✅ | `clearflight/core/config.py: csp_frame_ancestors` |
| 1.26 | Deleting an application (tenant): the built-in `default` is protected, history needs `?force=true`, cascading members / clients / credentials / history / directory (**system admin**) | ✅ | `clearflight/services/applications.py: delete`, `DELETE /applications/{id}` |
| 1.27 | CORS allow-list (off by default; no more `*` or Origin reflection) | ✅ | `clearflight/api/app.py: CORSMiddleware`, `security.cors_origins` |
| 1.28 | The login response carries no plaintext token by default (non-browser clients ask with `X-ClearFlight-Return-Token: 1`) | ✅ | `clearflight/api/routers/users.py: _login_payload` |
| 1.29 | CSRF double submit (`clearflight_csrf` cookie ↔ `X-ClearFlight-CSRF`), the constant `1` kept for compatibility | ✅ | `clearflight/api/app.py: _csrf_ok`, `security.csrf_legacy_constant` |
| 1.30 | One audit row per request: no `METHOD /path` added when a semantic action exists | ✅ | `clearflight/repositories/audit.py: has_action_for_request` |
| 1.31 | The `settings` block is not readable by every member: `/system/info` carries only the handshake keys, the full block lives on the administrator's `/system/inventory` | ✅ | `clearflight/api/routers/system.py: info / inventory` |
| 1.32 | `/system/info` is a handshake with **one shape for every caller** — build, `backend.effective`, `auth_required`, `credential_secret_configured`, `schema_version`, credential writability — so a new field cannot land on the wrong side of a role check (3.3.0 black-box DEF-008) | ✅ | `clearflight/api/routers/system.py: info`, `tests/test_qa330_defects.py` |
| 1.33 | `redact_url` handles libpq's keyword DSN (`user=... password=...`), not only the URL form — the pool kept a keyword DSN, so the "redacted" URL was the real password (DEF-008) | ✅ | `clearflight/core/db.py: redact_url`, `tests/test_qa330_defects.py: TestDef008Redaction` |
| 1.34 | `/system/metrics`, `/system/cleanup/status` and `/system/events/stats` require system admin (DEF-009); the Operations page draws only the app-scoped audit log for anyone else | ✅ | `clearflight/api/routers/system.py`, `web/js/pages/ops.js`, `tests/test_uiux_256.py` |
| 1.35 | The module inventory is system-admin only (`/modules`, `/modules/{name}`, `/modules/reload`): modules are the deployment's own code, the page only reports on them, and a workflow author calls them by name. The nav entry and the page follow the same rule | ✅ | `clearflight/api/routers/modules.py`, `web/js/app.js: navGroups`, `tests/test_modules_admin_only.py`, `tests/test_uiux_256.py` |
| 1.36 | The deployment inventory lives at `/system/inventory` behind `require_system_admin` (settings, row counts, pool DSN, PID, platform, ansible version + local modules, `key_id`); the Operations page reads it there and asks for nothing closed when the reader is not an administrator (DEF-008 follow-up) | ✅ | `clearflight/api/routers/system.py: inventory`, `web/js/pages/ops.js`, `tests/test_qa330_defects.py`, `tests/test_uiux_256.py` |

---

## 2. Component registry and releases

| # | Feature | Status | Entry point |
| --- | --- | --- | --- |
| 2.1 | The registry **lives in the database** (`components` + `component_pipelines`); read endpoints only query it and never scan the directory | ✅ | `clearflight/repositories/components.py` |
| 2.2 | Component cards: version, latest release, bound pipelines, tags | ✅ | `web/js/pages/components.js` |
| 2.3 | One component binds several pipelines (`id` is the identity) | ✅ | `clearflight/components.py: PipelineRef` |
| 2.4 | `env` demoted to an optional label (may be empty or repeated) | ✅ | Same |
| 2.5 | Default pipeline (`default: true`) with one-click switching | ✅ | `PUT /components/{name}/default-pipeline` |
| 2.6 | Binding parameter form (reads the workflow `vars`; historical params shown read-only) | ✅ | `web/js/params-form.js` |
| 2.7 | Release dialog: pick the pipeline, version suggestion, manual gates preserved | ✅ | `web/js/pages/components.js: openRelease` |
| 2.8 | Next-version inference (semver, never raises) | ✅ | `clearflight/services/versions.py` |
| 2.9 | Release evidence: status / component version / pipeline / per-stage durations | ✅ | `web/js/pages/releases.js` |
| 2.10 | Cancelling a release (while running) | ✅ | `POST /releases/{id}/cancel` |
| 2.11 | Release logs (aggregated per release) | ✅ | `GET /releases/{id}/logs` |
| 2.12 | Deleting release-evidence rows | ⛔ | The evidence is append-only; the endpoint was removed (405) |
| 2.13 | Ledger pagination / filtering by component and status | ✅ | `clearflight/services/releases.py: list` |
| 2.14 | ~~One-way yml mirror~~: every write rewrote `<name>.yml`, preserving comments and key order | ⛔ | Removed in 3.1.0: a write touches the database only. `GET /components/{name}/yaml` still renders the export text on demand (2.28) |
| 2.15 | Creating a component in the UI (**application admin**; form → a database row; **no git access at creation**, version fixed at 0.1.0) | ✅ | `POST /api/v1/components` |
| 2.16 | Live repository info (fetched only when a component is opened: default branch + tags, click a tag to fill the version; 60s cache, refreshable) | ✅ | `GET /api/v1/components/{name}/refs`, `clearflight/services/git_probe.py` |
| 2.17 | **Release standard (Control)**: a system-level singleton template, 7 rule types, lint before save + optimistic lock + audit | ✅ | `clearflight/services/control.py`, `clearflight/repositories/controls.py` |
| 2.18 | Rule types: require_stage / allow_stages / require_step / require_module / forbid_module / require_order / require_var | ✅ | `clearflight/services/policy.py` |
| 2.19 | The gate: releases and runs validated in one place; `block` returns 422 with structured violations, `warn` lets things through | ✅ | `clearflight/services/runs.py: create / run_sync` |
| 2.20 | Blast radius: enumerate workflows across applications; evaluated even at `off` (to decide whether to enable it) | ✅ | `GET /api/v1/control/status` |
| 2.21 | Rule preview (evaluate unsaved rules without persisting) | ✅ | `POST /api/v1/control/preview` |
| 2.22 | Release-dialog interception: red bar + violation details + disabled button; a failing policy service never blocks people | ✅ | `web/js/pages/components.js: openRelease` |
| 2.23 | Escape hatch `CLEARFLIGHT_POLICY_ENFORCE=0` (process-wide off) | ✅ | `clearflight/core/config.py` |
| 2.24 | Compliance check of a single workflow | ✅ | `GET /api/v1/workflows/{name}/compliance` |
| 2.25 | Editing component metadata (display name / description / repository / owner / default version; the name is read-only, fields absent from the payload are preserved) | ✅ | `PUT /api/v1/components/{name}` |
| 2.26 | Component writes tightened: create / edit / change binding / change default all require **admin of the current application**; non-admins see no entry, the API returns 403 | ✅ | `clearflight/api/routers/components.py`, `web/js/pages/components.js` |
| 2.27 | ~~Component yml as an **import** source~~: dropped-in files and "Rescan" fed the registry (`origin=file`) | ⛔ | Removed in 3.1.0: the registry has one entrance (UI / API). A file on disk is never read. The bundled `components/*.yml` examples are no longer shipped, and 3.4.3 removed `COMPONENTS_DIR` and the example installer that read it |
| 2.28 | Component yml as an **export** format: `GET /components/{name}/yaml` returns the text for moving components between applications; "Export yml" in the edit dialog downloads `<name>.yml` (rendered from the row, never read back) | ✅ | `clearflight/api/routers/components.py`, `web/js/pages/components.js: exportComponentYaml` |
| 2.29 | Revision token `mtime_ns` (a row version increasing on every write): simultaneous edits from two pages make the later one 409 instead of overwriting | ✅ | `components.updated_ns` |
| 2.30 | ~~File state~~ `file_state`: `synced` / `pending` / `detached` described how the row related to its yml file | ⛔ | Removed in 3.1.0: with no file channel there is no state to report. The `file_*` columns stay in the frozen baseline table but are no longer read or written |
| 2.31 | ~~Import serialisation~~: directory scans were serialised so a cold start imported once | ⛔ | Removed in 3.1.0 with the import path itself; concurrent creates now collide on `UNIQUE (application_id, name)` and return 409 |
| 2.32 | **Two views** on the Components page: cards (default) / list; the choice is stored in `localStorage` and survives refresh and navigation; the list has select-all in the header, an indeterminate state, and highlighted rows | ✅ | `web/js/pages/components.js: componentTable`, `web/css/components.css` |
| 2.33 | **Bulk tagging**: tick components in the list view → add `tags:` to several at once (application admin); case-insensitive dedupe, ≤32 characters each, ≤20 per component; an invalid tag rejects the batch (400), and concurrency conflicts go to `skipped` rather than being swallowed | ✅ | `POST /api/v1/components/tags`, `ComponentService.add_tags`, `tests/test_component_tags.py` |
| 2.34 | Tags live on the row (`tags_json`) and survive a metadata edit; an exported yml lists them under `tags:`, and a component with no tags exports without the key | ✅ | `clearflight/repositories/components.py`, `clearflight/components.py: render_component_yaml` |
| 2.35 | **Release-evidence tags**: tick several releases on the Releases page → tag them at once; the rules are shared with component tags (`services/labels.py`), validation precedes writing; tagging only requires sign-in (the same level as cancelling a release) | ✅ | `POST /api/v1/releases/tags`, `ReleaseService.add_tags`, `tests/test_release_tags.py` |
| 2.36 | **Search releases by tag**: `prod hotfix` in the toolbar box, multiple tags are AND, case-insensitive; suggestions from `GET /releases/tags`; the filter is mirrored into the URL (`?tag=`) and stacks with other filters | ✅ | `clearflight/repositories/releases.py: page`, `web/js/pages/releases.js`, `tests/test_ui_release_labels.py` |
| 2.37 | **Bulk tag removal**: "− Remove tag" in the bulk bar on the component list and the release evidence table; candidates list only tags the selection actually carries (ordered by holder count, greyed once clicked), annotated "N/M have it", objects without the tag skipped silently; no 20-tag ceiling check | ✅ | `web/js/label-dialog.js`, `tests/test_ui_component_labels.py`, `tests/test_ui_release_labels.py` |
| 2.38 | The bulk-label dialog merged into one: the two implementations from 2.17 / 2.18 (copy, validation, candidate logic) moved into `label-dialog.js`, with pages passing only targets / submit / onDone | ✅ | `web/js/label-dialog.js` |
| 2.39 | **The SCM credential became a selector**: the Workflow source dialog lists the current application's `scm` credentials (previously a free-text name, where a pasted token produced `Credential not found: ghp_...`); with none it offers a link to the Credentials page, and a name that no longer exists stays listed as "not found" | ✅ | `web/js/pages/applications.js`, `tests/test_ui_workflow_source.py` |
| 2.40 | **Sync results told honestly**: the request timeout went 20s → 90s (the backend git limit is 300s), the button shows "Syncing…"; a non-empty `workflow_sync_error` keeps the dialog open with the verbatim error instead of a "saved and synced" toast; changing the repository URL runs `git remote set-url origin` first, fixing "a new repository still pulled the old address" | ✅ | `clearflight/services/workflow_sync.py`, `web/js/api.js`, `tests/test_workflow_repo.py` |
| 2.41 | **Paste an SCM token at registration**: the "SCM credential name" field became "SCM access token (optional)" — referencing a credential by name before the application exists can only fail; the server creates an `scm` credential after creating the application (named after the host, `scm-github-com`), binds it and syncs, inferring the username per host (GitHub `x-access-token` / GitLab `oauth2`) | ✅ | `clearflight/services/applications.py`, `web/js/pages/applications.js`, `tests/test_application.py`, `tests/test_ui_workflow_source.py` |
| 2.42 | **The old `workflow_*` field is gone**: registration and the application payload no longer accept `workflow_credential` / `workflow_token` / `workflow_username` (old test data is ignored, no compatibility alias); the register form uses only `scm_token` / `scm_username`, and a token without a repository URL still returns 400 | ✅ | `clearflight/services/applications.py` |
| 2.43 | **Component templates** (3.2.0): an application admin declares an ordered list of typed fields (11 types, ≤40 fields, ≤50 templates), stored in `component_templates`; a component points at one (`components.template_id`) and keeps its values in `components.custom_json`. Additive migration `m0005`, so unbound components behave exactly as before | ✅ | `clearflight/services/component_templates.py`, `clearflight/migrations/m0005_component_templates.py`, [`docs/component-templates.md`](component-templates.md) |
| 2.44 | **A template describes metadata only**: bindings stay in `component_pipelines`, policy stays in `control`; `required` is enforced when a component is **saved**, never when it is released — an empty required value only adds a "N required empty" chip to the card | ✅ | `ComponentTemplateService.field_issues`, `web/js/pages/components.js: customBlock` |
| 2.45 | **In-place evolution with a safety net**: adding a field or removing an empty one saves straight through; removing or retyping a field that holds values returns 409 naming every affected component and field, and only `force=true` proceeds. `POST /{id}/check` is the same computation as a dry run (nothing written) | ✅ | `ComponentTemplateService.update / check / _blocking` |
| 2.46 | **Values survive schema edits**: a removed key stays in `custom_json` (hidden; adding the key back restores it), a retyped key is cleared (with `force`), and a key that is no longer declared is never validated. Unknown keys are rejected (422) so a typo cannot be stored invisibly | ✅ | `validate_custom`, `_clear_values` |
| 2.47 | **Field keys are immutable** (renaming is "remove one, add another" — the value cannot follow), labels are user data shown verbatim and never translated, and properties that do not apply to a type are cleared on save so switching type cannot leave a stale limit | ✅ | `_normalise_field` |
| 2.48 | **Template UI**: `#/component-templates` (admin only; read-only members get "Administrators only"), a list pane with field count + usage, collapsible field cards with ↑/↓ and a read-only *Preview* tab, and a 409 dialog that lists what would be lost before "Apply anyway" | ✅ | `web/js/pages/component-templates.js`, `web/js/schema-form.js` |
| 2.49 | **Components carry their template**: the create/edit dialog gains a template selector and the template's form (a 422 lands under the offending control); switching templates keeps the values the new template still declares; the card shows ≤4 on-card values then `+N` (hidden ones in the tooltip); the list view names the template and the toolbar filters by it, and free-text search also matches custom values | ✅ | `web/js/pages/components.js`, `tests/test_ui_component_templates.py` |
| 2.50 | **Templates in the export and the audit trail**: `GET /components/{name}/yaml` writes `template: <name>` plus `custom: {...}` (empty values omitted, still one-way); `component_template.create / .update / .delete` are audited, and the component audit records the template and the added / removed keys | ✅ | `render_component_yaml`, `ComponentTemplateService._audit` |
| 2.51 | **3.2.1 review fixes**: step names go through the same plain-identifier rule as stage names (a `../../pwn` step reported `valid: true`); `url` fields must be an `http(s)` link instead of "anything up to 2,048 characters"; `PUT /components` answers `200 changed=false` when `custom` / `template` already match what is stored (one no-op semantics, not two) | ✅ | `clearflight/schema.py::_plain_identifier`, `clearflight/services/component_templates.py::_is_link`, `clearflight/services/components.py::update` |
| 2.52 | **The browser-storage sweep is shape-based** (3.2.2): 3.2.1 added the missed generation to an explicit list of old product names, but a list only cleans what somebody remembered to add — the sweep now treats any `*.ui.prefs` / `*.appSecrets` outside the current namespace as a leftover, so the next rename needs no edit, and two in-namespace leftovers (secrets in `localStorage`, the dotted `applicationSecrets` key) are removed explicitly. Shipping code names no obsolete product; only fixtures seed real old keys | ✅ | `web/js/store.js`, `tests/test_ui_smoke.py` |
| 2.53 | **The component list uses the window, and lets the reader choose its columns** (3.2.3): the card grid keeps the 1400px reading width, the table takes the wide tier — the page toggles `app__content--wide` itself, because "wide" depends on the view on screen rather than on the route. "Show columns (n/4)" turns Labels / Version / Last release / Owner off and stores the choice in `localStorage` (a reading preference, not application configuration: the columns belong to the product, so there is nothing to share); the name, the selection box and the release button always stay, and the last visible column cannot be turned off | ✅ | `web/js/pages/components.js`, `web/css/components.css`, `tests/test_ui_component_list.py` |
| 2.54 | **Every list page uses the window, in both directions** (3.2.4): the pages whose content is a table (releases / members / accounts / schedules) join `WIDE_PAGES` and use the window up to 1920px, where they used to leave 250px of empty margin each side; card pages and the run feed keep the 1400px reading width, because a full-width card is a strip and the feed pushes each duration away from its run. A table taller than the window is sized by `polish.js` to the height left under the filters (`data-fill`), scrolls inside its own box with `th` pinned and the pager reserved on screen, so the page itself stops scrolling; under 901px the page stays the scroll container | ✅ | `web/js/app.js::WIDE_PAGES`, `web/js/polish.js::fitFills`, five list pages |
| 2.55 | **Every page uses the window, in both directions** (3.3.0): the rule of 2.54 reaches the rest of the product. Runs, Credentials, Operations, Pipelines, Modules, Applications and both template editors join `WIDE_PAGES`; the table- and row-shaped collections (the run feed, the credential list) are their own scroll panes (`data-fill` + `.fill-scroll`), so a twenty-row list keeps its filters, stats and pager on screen while the rows scroll — a card grid is not (2.56). Card pages take the width by **adding columns** (`.card-grid`: 680px cards go from one column at 1440 to two at 1920, the narrow application cards from two to three) because measured at 1920 a single full-width application card put its name at one edge and its buttons at the other with 1400px of nothing between. Two routes keep the 1400px reading width on purpose: the component registry decides per view (table wide, cards not) and the release-policy form | ✅ | `web/js/app.js::WIDE_PAGES`, `web/css/components.css::.card-grid`, `tests/test_uiux_251.py` |
| 2.56 | **A card grid scrolls with the page, not inside a pane** (3.3.0): 2.55 gave every collection a pane; on a 1080×640 window that pane was 200–465px, so the fourth application card was cut in half, the fifth was out of sight, and the space below them stayed empty at the same time. A card list has no header row to pin, so it takes its natural height and the page scrolls — the note above `fitFills` already said cards are read that way. Tables are unchanged | ✅ | `web/js/pages/applications.js`, `web/js/pages/workflows.js`, `web/js/pages/modules.js`, `tests/test_uiux_251.py::test_a_card_page_is_scrolled_by_the_page_not_a_pane` |
| 2.57 | **Search the release evidence** (3.3.0): the toolbar box matches the version, the component, the pipeline or the release id, case-insensitively and as a substring (`q` on `GET /releases`); it ANDs with the component / status / label filters, is mirrored into the URL (`?q=`) so a refresh keeps it, and is debounced 350ms with the rows redrawn under the toolbar so the caret stays in the box. `_like()` escapes `%` and `_`, so `rate_100` does not find `rate_1x0` and a lone `%` does not answer with the whole table | ✅ | `clearflight/repositories/releases.py::page`, `web/js/pages/releases.js`, `tests/test_releases.py::TestReleaseSearch`, `tests/test_uiux_251.py::test_the_ledger_search_filters_and_keeps_the_caret` |
| 2.58 | **The run page stops redrawing itself under the reader** (3.3.0): "expanding a step, or opening the log tab, the page jumps and flashes". Three causes, one mistake — redrawing the whole page when a number had moved. (a) The poll (4s) and every step event called `paint()`, which replaced the tab body; a stage or step kept "open" inside the component instance, so each redraw put it back to its status default and the panel the reader had opened snapped shut — a step that auto-opened while running also collapsed the moment it succeeded. Open state now lives in a map the page owns, and a panel that opened in front of the reader stays open until they close it. (b) The console was rebuilt from scratch on each redraw; worse, the incremental list was defeated by the update callback rewriting the key it was matched by, so from the third repaint every line was recreated. The node is now kept and moved back into place, the buffer is swapped through `sync()`, only lines whose text or query changed are re-highlighted, the tail-following belongs to a scroll listener instead of the geometry of a detached node, and scroll position is restored after the move. (c) A `run` event carries the run row without its stages and the handler assigned it to the snapshot: every status change flashed "no stages yet" until the next poll. It is merged now. Redraws are also skipped when the model did not change (a render key over the statuses, durations, counts and tab), the tab body keeps its measured height across redraws so nothing lurches for a frame, and a collapsed stage no longer asks for a refresh per log line | ✅ | `web/js/pages/run-detail.js`, `web/js/components.js::StepRow / StageCard / LogConsole`, `tests/test_uiux_252.py` |
| 2.59 | **The interface uses the product's vocabulary, not the implementer's** (3.3.0): 74 English source strings were rewritten where the literal translation described the data model instead of the action — `Bind pipelines` became **Choose pipelines**, equation-style labels became instructions (`Blank = repository root` → **Defaults to the repository root**, `May be left blank` → **Optional**), the three release-policy levels now spell out what they do (`Off — not checked`, `Warn — flag but allow`, `Block — refuse the release`), and page blurbs became sentences. Three places that glued two translated fragments together (`t('A') + t('B')`) became one key with placeholders, because a concatenation cannot be reordered by a translator. Both dictionaries follow the same rule (`填了仓库就必须给分支` → `填写仓库后，请选择分支。`); dead keys were dropped and a duplicated one merged. No route, API field, table name or code identifier changed | ✅ | `web/js/i18n/zh-CN.js`, `web/js/i18n/zh-TW.js`, `tests/test_i18n.py`, `tests/test_uiux_251.py` |
| 2.60 | **The release table's stage dots sit under their headers, and read as a status rather than an alarm** (3.3.0): the header cell was centred and the body cell was not — `.stage-cell { text-align: center }` lost the cascade to the more specific `.table td { text-align: left }`, so every dot sat at the left edge of its cell (33–46px off on a 110px column, which reads as a column that has slipped). The rule is now `.release-table td.stage-cell`, and the assertion measures both directions at 1440 and 1920 (≤1px, previously −45.6px). The same pass draws the dot at 80% of the status colour mixed toward the surface — eight columns of fully saturated dots read as an alarm — while every state still measures ≥3.3:1 against the row in both themes, so colour alone carries the verdict | ✅ | `web/css/components.css`, `tests/test_uiux_251.py::test_stage_dots_sit_under_their_headers` |
| 2.61 | **The list pager can go back, and it says where it is** (3.3.0): a black-box pass over the three lists (DEF-001…005) found two real bugs. "Previous" from page 3 landed on page 1 — the pages kept one cursor, the one that opens the *next* page, and implemented Previous by clearing it, and an empty cursor means page 1, so page 2 was unreachable. Two quick clicks on "Next" advanced one page, because both read the cursor that only moves after the first response. The visited cursors are now a stack (`web/js/pagination.js`, shared by the release evidence, runs and credentials), the pager ignores clicks while a request is in flight, and the strip shows the page number with the rows it covers (`第 2 页 · 21–40，共 78 条` — total only while unfiltered, since the stats are unfiltered), offers 20/50/100 rows per page, and records `page` / `size` in the URL so a refresh or a shared link restores the page (walking forward from page 1, capped at 25 pages). Nine browser cases on 41 credentials and 25 runs: page 3 → back → page 2, a delayed double click sends one request, reload keeps page 3, size 50 shows 41 rows, both ends disabled, a filter and a page number coexist. All nine fail on the old code | ✅ | `web/js/pagination.js`, `web/js/components.js::Pager`, `web/js/pages/{releases,runs,credentials}.js`, `tests/test_uiux_253.py` |
| 2.62 | **Field explanations sit behind a “?” beside the name, not under every control** (3.3.0): a release dialog stacked six grey sentences under six controls and read as documentation — the fields themselves stopped standing out. Every form now shows the explanation as an icon next to the label: hover, keyboard focus or a tap opens a bubble, and on a phone a tap pins it. The bubble is positioned from the icon's rect (`position: fixed`) because an absolutely-positioned tip gets clipped by the dialog body's scroll container; it opens to the right of the name, flips left when there is no room, drops underneath at phone width, and is clamped inside the viewport with a small arrow pointing back at the icon. `Esc`, any scroll, a click elsewhere or moving the mouse away closes it. Covered: the release dialog, new/edit component, component templates (including each field's `help`), the register-application form, workflow source, credential instance and type, members, roles, accounts, schedules, release evidence, release policy, the label dialog, sign-in/register, the change-password dialog and the run-page step input form. What stayed visible is what is not a field explanation: live status (“reading repository…”, “no SCM credentials yet”), empty states, validation errors, a link that starts a task, and whole-dialog notes. Two new keys, `Field help` and the release note that folds two sentences into one | ✅ | `web/js/components.js::FieldHint`, `web/js/{schema-form,params-form}.js`, `web/js/pages/*.js`, `web/css/components.css`, `tests/test_uiux_254.py` |
| 2.63 | **A template with no fields previews instead of taking the editor down** (3.3.0): a black-box pass (CF-TEST-20261114-02, DEF-006) created a template, added nothing, pressed Preview — and the whole page was replaced by `Uncaught TypeError: Spread syntax requires ...iterable[Symbol.iterator]`. `SchemaForm`'s body returned a single node when the template had no fields and an array when it had some, and the caller spread the result unconditionally, so the most common first step after “new template” was the one that threw. The body now always returns a list, and the empty form says “This template has no fields yet.” where the controls would be. The preview pane also reports a rendering failure in place instead of letting it escape into the page: it draws a schema someone is still editing, and losing their unsaved fields to a drawing bug is the worse outcome | ✅ | `web/js/schema-form.js`, `web/js/pages/component-templates.js`, `tests/test_uiux_255.py` |
| 2.64 | **A release evidence template can be exported to YAML and imported back** (3.3.0): the field editor is precise but long — a twelve-field sheet is a dozen expanded cards, each with seven selects — and the same shape is wanted on a second application, or in a review. "Export YAML" downloads the template (name, display, description, workflow, sections in order, fields in order, every non-default attribute: `pick`, `format`, `fallback`, `stage`/`step`, `section`, `width`, `emphasis`, `help`), with defaults omitted so a person can read it. "Import YAML" takes pasted text or a `.yml` file and writes through `create` / `update`, i.e. the same `validate_schema`, the same "one template per pipeline" rule, the same audit trail (tagged `source: yaml`) — the text is a transport for the schema, never a second source of truth, so `GET /ledger-templates/{id}/yaml` is an export and is never read back into a database. An import that lands on a pipeline that already has a template answers 409 naming the owner (`template_id`, `template_name`, `template_display`), and the dialog turns that into "replace it?" instead of a red line the reader has to interpret. YAML typing is checked rather than coerced: `ref: true` or `label: 2024` is a 422 ("put it in quotes") because `str(True)` would become a ref that matches nothing; unknown keys, an empty mapping key, a duplicate key and a non-mapping document each name the line. The body is capped at 200 KB and a chosen file at 512 KB. Export/import is administrator-only, like every other write here | ✅ | `web/js/pages/ledger-templates.js`, `clearflight/services/ledger_templates.py`, `clearflight/api/routers/ledger_templates.py`, `tests/test_ledger_templates.py`, `tests/test_ui_ledger.py` |
| 2.65 | **A component template can be exported to YAML and imported back** (3.3.0): the field editor is one collapsed card per field and seven controls per card, and the same shape is wanted on a second application, so the page grew two buttons. \"Export YAML\" downloads `<name>.yml` (name, display, description, fields in order, every non-default attribute: `required`, `width`, `group`, `options`, `default`, `placeholder`, `help`, `pattern`, `max_length`, `min`/`max`/`step`, `max_items`, `unit`, `show_on_card`), with defaults omitted so a person can read it, and an option whose label equals its value written as a plain string. \"Import YAML\" takes pasted text or a `.yml` file and writes through `create` / `update`, i.e. the same `validate_fields`, the same \"one name per application\" rule, the same audit trail (tagged `source: yaml`) -- the text is a transport for the schema, never a second source of truth, so `GET /component-templates/{id}/yaml` is an export and is never read back into the database. An import whose `name` is taken answers 409 naming the owner (`template_id`, `template_display`, `usage`), and the dialog turns that into \"Replace it?\" instead of a red line. A replace is a schema edit, not a file copy: removing or retyping a field that components have filled in is the same 409 the editor gets, so it asks the same second question and retries with `force`. YAML typing is checked rather than coerced -- `default: true` on a text field, `label: 2024` or `required: \"no\"` is a 422 saying \"put it in quotes\" / \"true or false\" -- because `str(True)` would become a value nobody wrote. Every value *inside* a `json` default is checked the same way (3.3.0 review): YAML knows types JSON does not, so `when: 2024-11-14` arrived as a `date`, passed the top-level "a mapping or a list" check, and turned the import into a 500 inside `json.dumps`; it now answers 422 naming the path (`default.when`), and the quoted form still works. Unknown keys, an empty or duplicate key, and a non-mapping document each name their line, and a document nested past the parser's stack says so instead of raising. The body is capped at 200 KB and a chosen file at 512 KB. Export/import is administrator-only, like every other write here | ✅ | `web/js/pages/component-templates.js`, `clearflight/services/component_templates.py`, `clearflight/api/routers/component_templates.py`, `tests/test_component_templates.py`, `tests/test_ui_component_templates.py` |
| 2.66 | **A developer's application card offers only "switch", because that is all they can do** (3.3.0): every card drew the same "⋯" for everyone — Members, Workflow source, Sync repository, Rotate secret — and for a plain member each one answered 403. A menu whose items all fail reads as a broken page rather than as a permission, so the items are now filtered by the same rule the backend uses (`check_app_admin`: application admin, operator token, or system administrator), and when nothing survives the "⋯" is not drawn at all. "Local secret" stays for a developer when the application actually has a secret: it is not a change to the tenant, it is the key kept in this browser and sent as `X-Application-Secret`, and without it the switch button would fail silently. An unprotected application leaves a developer with exactly one action, which is the rule | ✅ | `web/js/pages/applications.js`, `tests/test_uiux_256.py` |
| 2.67 | **The release evidence table's pager sits on the table's right edge, and offers ten rows** (3.3.0): the strip was centred under a left-aligned table, so the eye travelled back to the middle after every Next, and it read as belonging to the page rather than to the list; it is now flush right — within a pixel of the table's own right edge, the same edge as the toolbar buttons above — and it still wraps on a phone. Rows per page lost its 20 minimum: 10 is the size a reviewer wants while comparing two releases, so `PAGE_SIZES` starts there and the default stays 20 (an unchanged page size keeps the URL clean). The choice really reaches the request: `limit=10` is what the next call sends, not just a label | ✅ | `web/js/pagination.js`, `web/js/components.js`, `web/css/components.css`, `tests/test_uiux_256.py` |
| 2.68 | **The modules page has no Rescan button and no scanned-directory line** (3.3.0): custom modules are system-level code that whoever maintains the deployment drops into `modules/`; nothing on that page changes them, and the listing already re-scans on its own — the cache is keyed by each file's mtime and size, so a new or edited file invalidates it and appears on the next visit. The button was a chore with nothing behind it, and the path was deployment detail: for anyone who is not an operator the settings are trimmed, so the line even read "(not configured)" on a perfectly configured instance. What is left is the count ("7 modules") and the cards | ✅ | `web/js/pages/modules.js`, `web/js/i18n/zh-CN.js`, `web/js/i18n/zh-TW.js`, `tests/test_uiux_256.py` |
| 2.69 | **Every sidebar entry has an icon** (3.3.0): `ICONS` covered seven of the fourteen nav entries, and `navIcon()` answered a missing key with an empty `<span>` — the label stayed aligned, so the result was a column where some rows had a drawing and some had a hole. Runs, scheduled tasks, members, accounts, release policy, component templates and release evidence now have one each, drawn on the same 24×24 grid with the same 1.6 stroke and round joins; neighbours that share an outline are told apart by what is inside it (a play mark vs. clock hands, one person vs. two, a grid vs. a grid with a cell to add) | ✅ | `web/js/app.js`, `tests/test_uiux_256.py` |
| 2.70 | **The release policy can be exported to YAML and imported back** (3.4.0): the policy was the only configurable object that could not live in git — it was edited on one instance and re-typed on the next. "Export YAML" downloads `<name>.yml` carrying `name`, `description`, `enabled`, `enforcement` and `rules` (rule keys in a fixed order, so two exports of the same policy are byte-identical and a diff shows the rule that changed), and "Import YAML" takes pasted text or a `.yml` file and writes through `save` — same `lint_rules`, same version bump, same `expected_version` lock, same audit entry, now tagged `origin: yaml` so "someone replaced the whole policy from a file" is answerable. An unknown top-level key is rejected rather than ignored (`enforce: block` would otherwise leave the administrator believing a policy is in force), and an omitted key keeps its current value, so a file containing only `rules:` edits only the rules. Export is readable by any signed-in user, like the policy itself; import is system-administrator only | ✅ | `clearflight/services/control.py`, `clearflight/api/routers/control.py`, `web/js/pages/control.js`, `tests/test_control_api.py` |
| 2.71 | **A script step can no longer misreport what it produced** (3.4.1): three ways it failed without saying so are closed. A non-UTF-8 byte anywhere in the output used to raise `UnicodeDecodeError` in the reader thread, which swallowed it and closed the pipe — `rc=0`, `success`, and the rest of the log gone; invalid bytes are now replaced with `U+FFFD`, the stream continues, and `security_warnings` says the text is not byte-exact (both backends). `max_output_bytes` truncation is marked with a `[clearflight] … truncated at N bytes` line on stderr plus a warning, instead of ending mid-line as if complete, and the marker stays out of `stdout` so downstream `contains` checks keep their meaning. `context: off`, as the docs spell it, is no longer rejected as `got: false` (YAML 1.1 reads the unquoted value as a boolean) — the boolean is mapped back to `off`, while a boolean *true* is refused with the YAML rule named. Capability failures (`protect_system`, `allow_network: false`, `run_as`) now report the uid and `CapEff` of the module process — the account the backend connects as, not the one that started the API — and `run_as` names a misspelt user before asking for root | ✅ | `modules/clearflight_python_script.py`, `clearflight/backend_local.py`, `tests/test_python_script.py` |
| 2.72 | **A role-gated step waits on every entry point, and a script can read the inputs it was given** (3.4.2): `auto_approve_manual=True` is the historical default for API/CLI callers, and it turned every `trigger: manual` step into an automatic one — so a workflow declaring `roles: [qa]` submitted through a token ran straight through, and the role check (which only runs at a *waiting* gate) never happened. `RunService.create` now forces the flag to `False` as soon as any step declares `roles`, so the gate holds for API, Web UI, releases and schedules alike; steps without `roles` keep the old default, and the synchronous CLI path is untouched. Separately, the script context bundle read `variables["inputs"]` — a key that never exists, because input values live in their own rows — and coerced the `None` to `{}`, which also defeated the producer's own fallback, so `af.inputs` and `af.input("…")` were always empty. The engine now passes `step_vars["inputs"]`, which is rebuilt from the database and already contains the values submitted to this step's gate | ✅ | `clearflight/services/runs.py`, `clearflight/engine.py: _publish_script_context`, `tests/test_step_roles.py`, `tests/test_schedules.py`, `tests/test_script_context.py` |
| 2.73 | **Examples are documentation again, and the product stops installing them** (3.4.3): `paths.workflow_dirs` defaulted to `examples/` and the shipped `config.yaml` said so explicitly, so a fresh installation listed the bundled reference pipelines as its own workflows; both now default to `var/workflows`, matching `var/apps/<id>/workflows` for every other application. The installer is gone too — `POST /api/v1/system/seed-examples`, `clearflight/services/seed.py` and the "Load examples" button — because copying files into an application (and, for a git-sourced one, into a checkout that would be overwritten on the next sync) is not something a reference bundle should do at runtime. The onboarding guide keeps the component → pipeline → run diagram and now says where the files are; the restored demo pipelines use a placeholder `repo_url` and a `src_dir` variable instead of a bundled sample checkout | ✅ | `clearflight/core/config.py`, `config.yaml`, `clearflight/api/routers/system.py`, `web/js/components.js`, `docs/examples.md` |
| 2.74 | **Role gates are per-step, and the three edge cases that bit a script stop biting** (3.4.4): 3.4.2 forced the whole run into manual mode as soon as any step declared `roles`, dragging plain `trigger: manual` siblings into "waiting for a person" with no timeout — the decision now lives at the gate itself, so only a `roles:` step waits and a sibling keeps the caller's flag. `roles: [QA]` (uppercase) is rejected at load instead of silently becoming an administrator-only gate; `validate` warns about undefined roles and about `roles` on a non-manual step, and echoes `roles` / `trigger`. A NUL byte in step output no longer crashes the stdout write at the database — it is replaced with a visible `\x00` literal, other lines are kept, and the step keeps its real result. `af.input(key)` now also reads the single other gate that submitted `key` (and `af.input(key, stage=…, step=…)` names the gate), raising with the candidate list when several gates submitted the same key | ✅ | `clearflight/engine.py`, `clearflight/services/runs.py`, `clearflight/services/workflows.py`, `clearflight/schema.py`, `clearflight/core/text.py`, `clearflight/core/constants.py`, `clearflight/runtime/_clearflight_sdk.py`, `tests/test_step_roles.py`, `tests/test_schedules.py`, `tests/test_output_nul.py`, `tests/test_script_context.py` |
| 2.75 | **The build-file version reader speaks more than Maven and npm** (1.0.0-beta): `build_file` used to understand only `pom.xml` and `package.json`, so a Gradle, Cargo, Python, Helm, .NET or container component had to have its version typed by hand — which defeats the point of reading it from the branch. The reader is now dispatched on the base name (a path in a subdirectory behaves like the same name at the root) and covers `build.gradle` / `build.gradle.kts` (`version = "1.2.3"` in Groovy or Kotlin DSL, and a bare `version = 1.0`), `gradle.properties`, `Cargo.toml`, `pyproject.toml`, `setup.py`, `setup.cfg`, `Chart.yaml`, `pubspec.yaml`, `*.csproj` / `*.fsproj` / `*.vbproj`, `Dockerfile` / `Containerfile` (`LABEL version=`) and `composer.json` / `manifest.json` / `bower.json` alongside the plain `version`/`version.txt` family. TOML and ini parsing is **section-aware**, because every `[dependencies.*]` block in `Cargo.toml` carries a `version` of its own — the first one found would have been serde's. `Chart.yaml` takes the chart `version`, never `appVersion`; `pyproject.toml` with `dynamic = ["version"]` returns empty instead of a wrong number, and an unknown file still falls back to "type it yourself" rather than guessing | ✅ | `clearflight/services/git_probe.py`, `tests/test_build_file_version.py`, `web/js/pages/components.js`, `docs/operations.md` |
| 2.76 | **The token signing key is installed, not just implemented** (1.0.0-beta): the code already used a key independent of the credential key, but only the credential key was generated by `install.sh` and named in the docs — so a multi-replica deployment silently fell into "each process invents its own key" and answered random 401s to tokens its sibling had just issued. The installer now writes `CLEARFLIGHT_CLIENT_TOKEN_KEY` into the env file, the split (encrypt vs sign, rotation semantics) is documented in `docs/credentials.md` and the variable table, and the boot handshake publishes `settings.client_token_key_source` (`env` / `file` / `generated`) so a replica mismatch is visible instead of guessed at. Read-only by construction: the handshake never creates the key it reports on | ✅ | `deploy/install.sh`, `clearflight/core/client_token.py`, `clearflight/api/routers/system.py`, `docs/credentials.md` |
| 2.77 | **Key generation moved into a script that explains itself** (1.0.0-beta): the installer used to generate both keys in an inline heredoc — invisible in `--help`, impossible to rerun alone, and silent about which key was which. `deploy/gen_keys.py` is now the only producer: `--write` fills in what the env file is missing and keeps what is already set (so `install.sh` can call it on every run without rotating anything), `--force` is the only way to rotate, values are printed only in the default print mode while `--write` reports SHA-256 fingerprints so replicas can be compared without pasting secrets, and `--help` states both keys, the three places they are read from, and what losing each one costs. `install.sh` calls it instead of inlining secrets | ✅ | `deploy/gen_keys.py`, `deploy/install.sh`, `docs/credentials.md`, `deploy/README.md` |
| 2.78 | **A workflow can name its toolchain instead of hoping PATH agrees** (1.0.0-beta): `tools:` declares absolute paths (`npm: /usr/local/node20/bin/npm`) for `{{ tools.npm }}`, and each declared directory is prepended to every step's PATH — without that, `npm ci` still dies on `sh: 1: node: not found`, because the child it spawns comes from a `#!/usr/bin/env node` shebang, not from the substituted command. Paths are checked at preflight as the demoted step user (`runuser test -x`), so the sdkman-under-0700-home case fails with a usable message instead of root passing the check and the step failing later. `GET /api/v1/system/tools` reports what the runner actually has, resolved as the step user: an entry the step could not run comes back `runnable: false` with the reason, so the list never recommends `/root/.nvm/.../npm` to a workflow that will be executed as `clearflight-runner`. No built-in defaults: an undeclared workflow behaves exactly as before | ✅ | `clearflight/core/toolchain.py`, `clearflight/schema.py`, `clearflight/engine.py`, `clearflight/api/routers/system.py`, `tests/test_workflow_tools.py` |
| 2.79 | **Keys are generated by one Python script, and Windows has an installer** (1.0.0-beta): `deploy/gen_keys.py` replaces `gen-keys.sh`, so `install.sh` and `install.bat` run the same implementation — the idempotent `--write`, the adopt-from-`<data_dir>` rule, `--force` rotation and the fingerprint output are one code path with one test file. `--format cmd` / `--format powershell` print lines a shell can consume, while the default form stays an `EnvironmentFile=` line. New `start.bat` (creates `.venv`, installs requirements, loads the env file, serves) and `deploy/install.bat` (robocopy, venv, data dir, env file, keys) make the trial path work on Windows; `clearflight/core/hostenv.py` centralises the three questions that used to be an `AttributeError` there — `geteuid`, "can I demote", and `shutil.chown` — and privilege drop is reported as unavailable rather than attempted. Platform split, stated before it installs anything: no `setuid` on Windows, so steps run as the account that started the service | ✅ | `deploy/gen_keys.py`, `deploy/install.bat`, `start.bat`, `clearflight/core/hostenv.py`, `clearflight/core/runuser.py`, `tests/test_gen_keys.py`, `tests/test_hostenv.py` |
| 2.80 | **A written approval gate waits on every entry point, and there is no switch to skip it** (1.0.0-beta): the engine read an absent `trigger` as *manual* while the policy evaluator read it as *auto*, and the gap was covered by `auto_approve_manual` defaulting to true — so `require_step(trigger: manual)` passed on paper while an API call, a one-click release or a schedule ran straight through the gate. The two now share `schema.resolve_trigger`: nothing written means auto, `trigger: manual` means a person releases it on every channel, and `inputs` / `roles` keep gating on their own. `auto_approve_manual` is gone from the API (a request that still sends it gets a 422 that says why), from the services and from the three UI dialogs; `runs.auto_approve` stays only as history. A run already parked before the upgrade is not released by the new default | ✅ | `clearflight/schema.py`, `clearflight/engine.py`, `clearflight/services/policy.py`, `clearflight/api/schemas/runs.py`, `clearflight/api/schemas/releases.py` |
| 2.81 | **A rerun can be just the step you asked for** (1.0.0-beta): rerunning always carried the downstream chain, because those steps consumed the target's output and a half-new workspace would be read as if it were whole. When the chain is expensive or its results are already good, the operator can now pick `mode: "only"` and rerun the one step; `all` stays the default and is the only mode that resets anything else. The choice is two radios in the dialog (the downstream list sits under the default), travels as `mode` on `POST /runs/{id}/rerun` (anything else is a 422), is recorded in the `run.rerun` audit row, and narrows the role check to the target — an approval for a downstream step nobody is touching is neither demanded nor wiped | ✅ | `clearflight/engine.py: submit_rerun`, `clearflight/api/schemas/runs.py`, `web/js/pages/run-detail.js`, `tests/test_rerun_scope.py` |
| 2.82 | **Webhook notifications refuse SSRF** (1.0.0-beta): `notify.url` was handed straight to `urlopen`, so a workflow author could point it at `file://`, the instance metadata service or an internal admin API. `core/net.py` is now the single outbound choke point: http/https only (also enforced at submission), a connect-time peer check that rejects private/loopback/link-local/reserved addresses on the socket that was actually opened (DNS-rebinding can no longer race the validation), redirects refused, and a request-header whitelist that blocks `Host`/`Cookie`/`X-Forwarded-*`. Private egress stays available for on-premises webhooks via `CLEARFLIGHT_NOTIFY_ALLOW_PRIVATE`, off by default | ✅ | `clearflight/core/net.py`, `clearflight/services/notify.py`, `clearflight/schema.py`, `tests/test_notify_ssrf.py` |
| 2.83 | **Pinned dependencies are hashed and CVE-free** (1.0.0-beta): the lock carried 27 known CVEs (`cryptography`, `starlette`, `anyio`, `idna`) while install.sh and start.sh actually installed from `requirements.txt` (lower bounds, no hashes). The lock is regenerated with `pip-compile --upgrade --generate-hashes` (fastapi 0.165.2, starlette 1.10.0, cryptography 51.0.1, anyio 4.16.0, idna 3.21), installs with `--require-hashes`, `start.sh` no longer reaches the network on the start path, and CI runs `pip-audit --strict` as a release gate | ✅ | `requirements.lock`, `deploy/install.sh`, `start.sh`, `.github/workflows/test.yml` |
| 2.84 | **The component registry and the audit log take the release ledger's adaptive layout**: both pages now use the wide tier in every view; the component card grid spends the width on more columns, and the audit table sizes itself to the height left in the window (`data-fill`) with a wider, viewport-clamped details column instead of a fixed 460px pane and 260px detail cap | ✅ | `web/js/app.js::WIDE_PAGES`, `web/js/pages/ops.js`, `web/css/components.css`, `tests/test_ui_component_list.py`, `tests/test_uiux_251.py`, `tests/test_uiux_256.py` |
| 2.85 | **Python steps can read upstream artifacts across nodes**: `clearflight.artifact_path(name)` returns the workspace file when it exists and otherwise asks a service-side broker to restore it from the configured artifact store (GCS or local) into the workspace, without exposing cloud credentials to the script; `clearflight.artifacts` exposes the same named-artifact map as the template namespace | ✅ | `clearflight/runtime/_clearflight_sdk.py`, `clearflight/script_context.py::ArtifactBroker`, `clearflight/repositories/artifacts.py`, `tests/test_script_context.py`, `tests/test_python_script.py` |
| 2.86 | **Custom-module protocol output no longer shows up in step logs**: the local executor streamed a custom module's stdout (the ansible-protocol JSON result) into the run log and returned that envelope as the step's stdout, so when the ansible backend fell back to local (`rc=127`) the whole result -- `invocation`, `module_args`, `stdout` -- was printed as a wall of unrelated log lines. Module stdout is now captured without streaming, and the parsed `stdout`/`stderr` fields become the step result exactly like the ansible backend | ✅ | `clearflight/backend_local.py::_pump`, `_run_module_file`, `tests/test_modules.py`, `tests/test_python_script.py` |
| 2.87 | **Build-file version reading survives slow clones and says why it is blank**: the release dialog now prints "No build file set on this component" instead of leaving the repository strip empty, treats the first branch as selected when the remote does not advertise a HEAD symref (previously the select showed a branch but the auto-read was skipped because `r.branch` was empty), and gives `read_file_version`'s shallow clone 30 seconds instead of the 8 seconds used for `ls-remote` | ✅ | `web/js/pages/components.js`, `clearflight/services/git_probe.py`, `clearflight/services/components.py` |
| 2.88 | **The release dialog prefills only what the build file declares**: the "Suggested last+1 patch" chip and the `next-version` request are gone; the version box stays empty until the component's `build_file` version is read from the selected branch, and shows a hint when no build file is configured | ✅ | `web/js/pages/components.js`, `web/js/i18n/`, `tests/test_frontend_static.py` |
| 2.89 | **The release dialog no longer asks for an execution backend**: the select is gone and the release request omits `backend`, so the server default (`ansible` with local fallback) is always used and users never see the ansible/local choice | ✅ | `web/js/pages/components.js`, `tests/test_frontend_static.py` |
| 2.90 | **Component metadata is available to release workflows as `component_meta`**: `{name, branch, custom}` is injected into release params (protected like the ledger fields), `branch` comes from the release dialog's selection with the component's saved branch as fallback, and templates opt in via `{{ component_meta.custom.<field> }}` | ✅ | `clearflight/services/releases.py`, `clearflight/api/schemas/releases.py`, `clearflight/api/routers/releases.py`, `web/js/pages/components.js`, `tests/test_releases.py`, `docs/workflow-authoring.md`, `skills/clearflight-workflow/SKILL.md` |
| 2.91 | **Release dialog shows resolved component metadata in workflow var defaults**: a `vars` default such as `"{{ component_meta.custom.jenkins_url }}"` or `"{{ component_meta.branch }}"` is resolved against the component and prefilled into the Run parameters input (simple `{{ path }}` / `{{ path | default('x') }}` expressions only), refreshing when the branch or version changes without overwriting fields the user edited | ✅ | `web/js/params-form.js`, `web/js/pages/components.js`, `tests/test_frontend_static.py` |
| 2.92 | **Ansible module invocation logging is off by default**: every `AnsibleModule` used to write `Invoked with <arguments...>` to the host's journald/syslog via `_log_invocation()` (outside ClearFlight's run log and redaction), so a token in a non-`no_log` custom-module argument could land there. The ansible backend now injects `ANSIBLE_NO_TARGET_SYSLOG=True` by default; a step can still override it in its own `env:` block when a module needs target syslog output | ✅ | `clearflight/backend_ansible.py::_QUIET_ENV`, `tests/test_modules.py`, `tests/test_env_isolation.py`, `docs/api-reference.md` |
| 2.93 | **Artifact preview no longer opens off-screen as a grey backdrop**: `.modal-backdrop` used an implicit CSS grid track sized to the dialog's max-content, so a text artifact with one long unbroken line widened the track to ~1.4M px and centered the 880px preview dialog far outside the viewport while the API answered normally. The backdrop now caps its single track at the viewport (`minmax(0, 1fr)`) and the dialog has `min-width: 0; max-width: 100%` | ✅ | `web/css/components.css`, `tests/test_ui_artifact_preview.py` |
| 2.94 | **A new service instance restores the workflow checkout automatically**: the database keeps the application's pinned `workflow_rev`, but a fresh instance's local disk has no `data_dir/apps/<id>/workflow_repo`, so releases failed with "Workflow not found" until someone clicked Sync. `app_settings()` now detects a git-sourced app whose checkout directory is missing and restores it on demand by cloning and checking out the recorded rev (falling back to the branch head only if that commit is gone); an existing checkout is still never pulled automatically | ✅ | `clearflight/services/workflow_sync.py: ensure_checkout`, `clearflight/services/workflow_source.py: app_settings`, `tests/test_workflow_repo.py` |
| 2.95 | **The per-step artifact broker token is registered for log redaction**: `CLEARFLIGHT_ARTIFACT_TOKEN` is generated per Python step and passed through the module environment to the script's SDK; printing `os.environ` used to write it to the run log in clear because only credential plaintexts were registered with `redact`. The broker now registers its token on creation, so persisted stdout/logs show `********` while `clearflight.artifact_path()` keeps working | ✅ | `clearflight/script_context.py: ArtifactBroker`, `tests/test_python_script.py` |
| 2.96 | **Direct `os` process APIs are refused in Python steps**: `os.system`, `os.popen`, `os.exec*`, `os.spawn*`, `os.fork*` and `os.posix_spawn*` (on both `os` and `posix`) are wrapped by the audit guard and always raise `PermissionError`, even when `allow_subprocess` is true; scripts that need a child process must use `subprocess`, which remains governed by `allow_subprocess` | ✅ | `clearflight/runtime/_clearflight_guard.py`, `tests/test_script_context.py`, `modules/clearflight_python_script.py`, `docs/extending.md` |

---

## 3. Workflow definition and execution engine

| # | Feature | Status | Entry point |
| --- | --- | --- | --- |
| 3.1 | YAML parsing + validation (stage/step/needs/cycle) | ✅ | `clearflight/schema.py`, `clearflight/services/workflows.py` |
| 3.2 | Template rendering (`items`, `register`, `ctx.steps/stages`) | ✅ | `clearflight/templating.py` |
| 3.3 | Variable precedence (vars < params < user params < evidence fields) | ✅ | `clearflight/services/releases.py` |
| 3.4 | Serial stages + layered parallelism inside a stage by `needs` | ✅ | `clearflight/engine.py` |
| 3.5 | `parallel: false` falling back to serial with fail-fast cascade | ✅ | Same |
| 3.6 | Step-level / stage-level `when` | ✅ | Same |
| 3.7 | `retries` + backoff, `timeout` | ✅ | Same |
| 3.8 | `on_failure` rollback steps | ✅ | Same |
| 3.9 | Cancel (including terminating child processes) | ✅ | `clearflight/engine.py: cancel` |
| 3.10 | Single-step rerun with downstream (step-precise inside a stage, whole-stage across stages, including the transitive closure) | ✅ | `clearflight/engine.py: dependent_steps` |
| 3.11 | Rerun boundaries: terminal states only, snapshot first, approvals wait again, `when` re-evaluated, stages that never ran still have terminal step states | ✅ | `clearflight/engine.py: _rerun` |
| 3.11 | Triggering a single step manually | ✅ | `POST /runs/{id}/steps/{stage}/{step}/trigger` |
| 3.12 | Run snapshot (`run_dir/workflow.yml`) | ✅ | `clearflight/services/workflow_snapshot.py` |
| 3.13 | Two backends: local / ansible (`auto` falls back automatically) | ✅ | `clearflight/backend_local.py`, `clearflight/backend_ansible.py` |
| 3.14 | Dropping privileges for execution (`CLEARFLIGHT_RUN_USER` / `CLEARFLIGHT_DEMOTE`) | ✅ | `clearflight/core/runuser.py` |
| 3.15 | Concurrency and queues (active runs / parallel steps / queue max) | ✅ | `clearflight/engine.py` |
| 3.16 | Referenced playbooks / templates are not frozen into the snapshot | ⚠️ | Explained in the header of `workflow_snapshot.py` |
| 3.17 | Scheduling (cron): release / run kinds; no catch-up, overlapping runs skipped, pause/resume, run now; CAS claim prevents double firing | ✅ | `clearflight/services/schedules.py`, `clearflight/services/cron.py` |
| 3.18 | Schedules with **parameters**: the form is rendered from the chosen pipeline/workflow `vars` (prefilled from the binding's presets), values passed to release / run on every trigger; the list shows the parameter count and the chosen binding name (distinguishing the same pipeline bound twice) | ✅ | `web/js/pages/schedules.js`, `clearflight/services/schedules.py: _references`, `tests/test_schedules.py: TestScheduleParams` |
| 3.20 | Resuming from a breakpoint after a process restart: `recover()` returns interrupted steps to `pending`, the run to the queue, and the scheduler continues from that layer; steps that already succeeded are not re-run | ✅ | `clearflight/scheduling.py: recover`, `clearflight/repositories/runs.py: recover_orphans`, `docs/workflow-authoring.md` |
| 3.19 | Environment isolation: step subprocesses do not inherit the service environment (allow-list + the reserved `CLEARFLIGHT_*` namespace + explicit `CLEARFLIGHT_ENV_PASSTHROUGH`), on **both** backends; only four callback-wiring runner keys survive on ansible, the module search path travels as `-M` on the command line instead of `ANSIBLE_LIBRARY`, `CLEARFLIGHT_*` injections are whitelisted (unknown one fails the step), and a successful run with no task event raises instead of silently re-running the step | ✅ | `clearflight/core/child_env.py`, `backend_local.py::_sandbox_env`, `backend_ansible.py::_child_env`, `backend_ansible.py::_module_path_cmdline`, `tests/test_env_isolation.py` |

---

## 4. Runs, logs, and artifacts

| # | Feature | Status | Entry point |
| --- | --- | --- | --- |
| 4.1 | Run list: status filter, workflow filter, pagination | ✅ | `web/js/pages/runs.js` |
| 4.2 | Run detail: overview / stage DAG / logs / artifacts / release evidence / audit / context / raw data | ✅ | `web/js/pages/run-detail.js` |
| 4.3 | SSE live log stream + disconnect notice | ✅ | `GET /runs/{id}/events`, `web/js/components.js: LogConsole` |
| 4.4 | Log download (txt / jsonl) | ✅ | `GET /runs/{id}/logs/download` |
| 4.5 | Artifact list / text preview / download | ✅ | `GET /runs/{id}/artifacts*` |
| 4.6 | Context browsing: value summaries + full JSON on demand + search | ✅ | `web/js/pages/run-detail.js: contextTab` |
| 4.7 | Raw data collapsed by default (saving DOM) | ✅ | Same |
| 4.8 | Global event SSE + queue depth | ✅ | `GET /system/events`, `/events/stats` (**system admin** for the stats) |
| 4.9 | Metrics (JSON / Prometheus) | ✅ | `GET /system/metrics` (**system admin**) |
| 4.10 | Initiator (who started this run): built-ins `user` / `user_id` / `user_source` in `ctx`, shown in the list and detail | ✅ | `runs.actor/actor_id/actor_source`, `clearflight/engine.py::_run_actor`, `web/js/components.js` |
| 4.11 | Audit log queries | ✅ | `GET /system/audit` |
| 4.12 | Deleting a run (including files on disk) | ✅ | `DELETE /runs/{id}` (admin) |
| 4.13 | **Release evidence**: an administrator composes the fields a run is read by, from seven sources (run / var / context / input / report / artifact / literal); values resolve on read, nothing is stored; one ledger per workflow, no fallback | ✅ | `clearflight/services/ledger_templates.py`, `web/js/pages/ledger-templates.js`, [`release-evidence.md`](release-evidence.md) |
| 4.14 | Release evidence tab on the run detail page, with Markdown copy + download | ✅ | `web/js/ledger-view.js`, `GET /runs/{id}/ledger`, `/runs/{id}/ledger.md` |

---

## 5. Manual gates (step.inputs)

| # | Feature | Status | Entry point |
| --- | --- | --- | --- |
| 5.1 | A step declaring `inputs` blocks and waits | ✅ | The manual-gate branch in `clearflight/engine.py` |
| 5.2 | Input validation (type, required, enum, regex) | ✅ | `clearflight/schema.py: validate_input_values` |
| 5.3 | Submitting inputs and continuing (UI / API) | ✅ | `POST /runs/{id}/steps/{stage}/{step}/inputs`, the run detail form |
| 5.4 | One-click release from the ledger (the run starts immediately; a step declaring `trigger: manual`, `inputs` or `roles` still stops for a person) | ✅ | `clearflight/services/releases.py`, `clearflight/services/runs.py` |
| 5.5 | Gate timeout (`CLEARFLIGHT_MANUAL_GATE_TIMEOUT`) | ✅ | `clearflight/core/config.py` |
| 5.6 | Rerunning an approval step requires filling the form again (old values never auto-release, preventing a gate bypass) | ✅ | `clearflight/engine.py: _rerun`, `tests/test_rerun_deep.py` |

---

## 6. Credentials and keys

| # | Feature | Status | Entry point |
| --- | --- | --- | --- |
| 6.1 | Credential types (field schema + injectors) | ✅ | `clearflight/services/credentials.py` |
| 6.2 | Credential instance CRUD (unique by name within an application) | ✅ | `clearflight/api/routers/credentials.py` |
| 6.3 | Encrypted storage (Fernet; plaintext + a warning when unavailable) | ✅ | `clearflight/core/crypto.py` |
| 6.4 | Secret fields never echoed (`$encrypted$` placeholder) | ✅ | `web/js/pages/credentials.js` |
| 6.5 | Referencing `cred.name.field` in a workflow | ✅ | `clearflight/templating.py` |
| 6.6 | No reveal path over HTTP: secret fields are always `$encrypted$`, for administrators too (the service-level `reveal()` is troubleshooting-only and audited) | ✅ | `clearflight/services/credentials.py`, `clearflight/api/routers/credentials.py` |
| 6.7 | `CLEARFLIGHT_SECRET_KEY` rotation compatibility (old ciphertext still decrypts) | ⚠️ | `clearflight/core/crypto.py` |
| 6.8 | Personal (user-level) credentials: `owner_type` / `owner_id` on `credentials`, partial unique indexes (one name per application, one per person), expiry and last-used | ✅ | `clearflight/migrations/m0007_user_credentials.py`, `clearflight/repositories/credentials.py: Scope` |
| 6.9 | `user_credentials:` at workflow / stage / step, merged like `credentials`; the same name in both keys is a validation error | ✅ | `clearflight/schema.py`, `tests/test_user_credentials.py: TestWorkflowDeclaration` |
| 6.10 | Resolution by the run's identity: session user, or the schedule's owner; operator-token / CLI runs are refused, never downgraded to the service account | ✅ | `clearflight/engine.py: _preflight_credentials`, `tests/test_user_credentials.py` |
| 6.11 | `/me/credentials` (list / create-or-replace / update / delete / status) with no `owner` parameter and no reveal; the "My credentials" page | ✅ | `clearflight/api/routers/my_credentials.py`, `web/js/pages/my-credentials.js` |
| 6.12 | The Run dialog checks declared personal credentials before starting and names what is missing / expired | ✅ | `web/js/user-credentials.js`, `web/js/pages/runs.js`, `web/js/pages/workflows.js` |
| 6.13 | Schedule ownership: `schedules.owner_user_id`, "Runs as …" on the row, disabled with a reason when the owner leaves or is disabled | ✅ | `clearflight/services/schedules.py: _owner_problem`, `tests/test_user_credentials.py: TestScheduleOwner` |
| 6.14 | Administrator offboarding: delete another person's credential, never read it | ✅ | `DELETE /credentials/users/{username}/{name}`, `tests/test_user_credentials.py: TestPersonalCredentialAPI` |
| 6.15 | A personal credential is named after its type — the form has no name field, a second save replaces the token (200) instead of creating a sibling (201), rename is refused, and the preflight error lists the names the person does have | ✅ | `clearflight/services/credentials.py: upsert_for_user`, `web/js/credential-form.js: lockName`, `tests/test_user_credentials.py` |

---

## 7. Extensibility

| # | Feature | Status | Entry point |
| --- | --- | --- | --- |
| 7.1 | Custom module discovery (docs and options extracted by AST) | ✅ | `clearflight/modules.py` |
| 7.2 | Module execution (stdin JSON protocol) + `CLEARFLIGHT_ANSIBLE_LIBRARY` injection | ✅ | `clearflight/backend_local.py` |
| 7.3 | `clearflight_sonar_scan`: scan + wait for CE + quality gate; returns condition details (metric/actual/threshold) | ✅ | `modules/clearflight_sonar_scan.py` |
| 7.4 | `clearflight_sonar_gate`: checks the quality gate only (by analysisId / branch / PR), keeping `passed` and `blocked` separate | ✅ | `modules/clearflight_sonar_gate.py` |
| 7.5 | `clearflight_docker_build`: multiple tags / build args / target / platform, optional push; the password goes over stdin | ✅ | `modules/clearflight_docker_build.py` |
| 7.6 | `clearflight_jenkins_executor`: trigger a Jenkins job, follow the queue item, wait for the result (separate queue/build timeouts), attach to an existing `queue_id`/`build_number`, and write the console log + JSON status report for `artifacts:`; the token and secret-looking parameters are scrubbed from both | ✅ | `modules/clearflight_jenkins_executor.py`, `tests/test_clearflight_jenkins_executor.py`, `examples/ci.jenkins.yml` |
| 7.7 | `clearflight_python_script`: the application's custom-logic layer (the Jenkins Groovy job equivalent) — the script `import clearflight` to read this run's variables / parameters / earlier step results / manual inputs, take credentials per `step.credentials`, and return results with `clearflight.set_output`; four security layers: source allow-list + full-commit pinning + tokens kept out of argv/env, `unshare -m` mounting the Python install / `/usr` / `/etc` / the service's own code read-only, `prlimit` + process-group timeouts (network and subprocesses open by default, each closable per step), and a Python audit hook blocking writes outside the workspace and `ctypes` (`subprocess` / sockets too when a step closes them); credentials live only in memory, and on-disk files are unlinked before user code | ✅ | `modules/clearflight_python_script.py`, `clearflight/script_context.py`, `clearflight/runtime/`, `clearflight/core/config.py` |
| 7.8 | The Modules page (list, docs, options, reload) — **system administrators only**, like the API behind it | ✅ | `web/js/pages/modules.js`, `clearflight/api/routers/modules.py` |
| 7.9 | Built-in modules: hello / http_check / version_bump / sonar_scan | ✅ | `modules/` |
| 7.10 | Notifications: webhook / email, success and failure, redacted | ✅ | `clearflight/services/notify.py` |
| 7.11 | A notification failure never changes the run's verdict | ✅ | Same |
| 7.12 | Example seeding (into the current application's directory): workflows as files, components as rows, and the evidence templates whose pipeline is actually present | ✅ | `clearflight/services/seed.py` |
| 7.13 | Workflows from a git repository (pinned rev + manual sync) | ✅ | `clearflight/services/workflow_sync.py` |
| 7.14 | `clearflight_jenkins_executor` can download a build's archived Jenkins artifacts into `artifact_dir/<build_number>/...` (`collect_artifacts`, `artifact_include`, `artifact_max_bytes`) so the step's `artifacts:` collects them together with the console and report; paths are sanitised, downloads atomic, per-artifact failures reported in `artifact_errors` | ✅ | `modules/clearflight_jenkins_executor.py`, `tests/test_clearflight_jenkins_executor.py`, `examples/ci.jenkins.yml`, `skills/clearflight-workflow/SKILL.md` |

---

## 8. Operations and data governance

| # | Feature | Status | Entry point |
| --- | --- | --- | --- |
| 8.1 | Health / readiness checks (including schema version, user count, auth switches) | ✅ | `GET /system/health`, `/ready` |
| 8.2 | Retention cleanup (age + count, with dry-run) | ✅ | `clearflight/services/cleanup.py` |
| 8.3 | Database maintenance (`VACUUM ANALYZE`) | ✅ | `POST /system/db/maintain` |
| 8.4 | Background periodic cleanup thread | ✅ | `clearflight/services/cleanup.py` |
| 8.5 | Log rotation (application logs + run logs) | ✅ | `clearflight/core/logging.py` |
| 8.6 | Cleanup task status | ✅ | `GET /system/cleanup/status` (**system admin**) |
| 8.7 | Whole-database backup / restore | ⛔ | Use `pg_dump` / `pg_restore`; not built in |
| 8.8 | Multi-instance deployment | 🟡 | Since 2.15 state lives in PostgreSQL and leases hold; artifact directories and workspaces still need sharing (local disk) |
| 8.9 | External system configuration via `config.yaml` (env > file > defaults; syntax/type errors fail at startup) | ✅ | `clearflight/core/config_file.py`, `/system/inventory` |
| 8.10 | Layered tests: domain / HTTP / migrations / models / front-end static / **browser smoke** (really opens the page and clicks tabs, collecting JS errors) | ✅ | `tests/`, `docs/TESTING.md` |
| 8.11 | Static checking of the three ways `t` can be shadowed (declaration / function parameter / arrow parameter), with negative cases of its own | ✅ | `tests/test_frontend_static.py` |
| 8.12 | Route-based lazy loading + four cache tiers (first screen 25→14 requests, zero transfer on refresh) + automatic retry when boot fails | ✅ | `web/js/app.js`, `clearflight/api/app.py` |
| 8.13 | Built-in context gained `component` / `application_id` (injected on release, empty string otherwise; the key always exists); a single source for built-ins, `BUILTIN_KEYS`, with the Context tab marking "built-in" | ✅ | `clearflight/engine.py`, `clearflight/repositories/contexts.py` |
| 8.14 | Application custom roles + step role gates `roles: [qa]` (admin / system admin pass through) | ✅ | `clearflight/services/roles.py`, `clearflight/schema.py` |

---

## 9. Web UI

| # | Feature | Status | Entry point |
| --- | --- | --- | --- |
| 9.1 | Zero-build (native ES modules + one CSS file) | ✅ | `web/` |
| 9.2 | Three languages (simplified / traditional / EN, English as the source, switching without a reload) | ✅ | `web/js/i18n/` |
| 9.3 | Light/dark themes (follow the system + manual) | ✅ | `web/css/tokens.css` |
| 9.4 | Application switcher (listing only my applications) | ✅ | `web/js/app.js: appSwitcher` |
| 9.5 | Login / registration page | ✅ | `web/js/pages/login.js` |
| 9.6 | Members page (current application) | ✅ | `web/js/pages/users.js` |
| 9.7 | Responsive: drawer navigation at ≤900px, collapsing table columns at ≤560px | ✅ | `web/css/base.css`, `components.css` |
| 9.8 | Shared components: badge / icon / table / modal / toast / skeleton / empty state | ✅ | `web/js/components.js` |
| 9.9 | Keyboard reachable + visible focus | ✅ | Global `:focus-visible` |
| 9.10 | Static asset caching (against half-old/half-new blank pages) | ✅ | `clearflight/api/app.py` |
| 9.11 | Automatic translation coverage checking (against key/source drift) | ✅ | `tests/test_i18n.py` |
| 9.12 | Accounts page (system admin only): create / reset password / disable / delete | ✅ | `web/js/pages/accounts.js` |
| 9.13 | SSE events carry `id:`, and reconnects replay the last 500 via `Last-Event-ID` | ✅ | `clearflight/events.py`, `clearflight/api/sse.py` |
| 9.14 | Binary artifact preview returns 415 (no longer a 404 "file not found") | ✅ | `clearflight/services/runs.py: artifact_preview` |
| 9.15 | "Delete application" on the application card (system admin only; a 409 escalates to "delete anyway") | ✅ | `web/js/pages/applications.js: openDelete` |
| 9.16 | The front end sends `X-ClearFlight-CSRF` from the `clearflight_csrf` cookie (the constant only as a fallback on the first request after an upgrade) | ✅ | `web/js/api.js: csrfToken` |
| 9.17 | The top bar does not overflow at any breakpoint from 360 to 1920; inline actions at ≥1000px, folded into "⋯" below | ✅ | `web/css/base.css`, `web/js/app.js` |
| 9.18 | The drawer scrolls itself (`100dvh - brand - top bar`), reaching all 10 nav items at 390×667 | ✅ | `web/css/base.css: .app__sidebar` |
| 9.19 | Wide tables pin the action column and fold it into "⋯" at ≤700px; overflowing tables get a swipe hint and an inner shadow | ✅ | `web/css/components.css`, `web/js/polish.js` |
| 9.20 | A route renders its skeleton immediately (page header + 5 grey bars) instead of waiting blank | ✅ | `web/js/components.js: PageSkeleton` |
| 9.21 | Truncated elements get a `title` automatically (`polish.js` post-decoration: 1 place on desktop, 5 on mobile, 100% coverage) | ✅ | `web/js/polish.js` |
| 9.22 | WCAG AA contrast: `--fg-subtle` 5.44:1 (light) / 5.84:1 (dark), the primary button `--brand-cta` 5.21:1 | ✅ | `web/css/tokens.css` |
| 9.23 | Stat cards hold numbers only; status/role values became badges (`StatCard({ badge })`), and since 2.5.1 no longer use the smaller-font `text: true` | ✅ | `web/js/components.js: StatCard` |
| 9.24 | Empty-state icons are all SVG (`lock` / `users` / `clock` / `ruler` filled in, emoji only as fallback aliases) | ✅ | `web/js/components.js: EMPTY_ICONS` |
| 9.25 | Times all go through `fmtDateTime`, with the other format plus the raw ISO on hover; `Begin/End` show relative time only | ✅ | `web/js/components.js: TimeText` |
| 9.26 | Touch targets ≥36px (`btn--sm`) / 40px (inputs) / 42px (dialog buttons), only at ≤900px | ✅ | `web/css/components.css` |
| 9.27 | The top bar collapses by **measurement**: anything overflowing to the right folds into "⋯" (`is-cramped`), so longer languages, application names, or account names can no longer push through | ✅ | `web/js/app.js: fitTopbar` / `base.css` |
| 9.28 | Run verdicts / stage messages localised in the front end (`All stages succeeded` → the Chinese sentence), failure details passed through verbatim | ✅ | `web/js/components.js: runMessage` |
| 9.29 | cron expressions described per language (every day at 05:00 / weekdays at 09:30 / Monday, Wednesday…), falling back to the server's English sentence when unrecognised | ✅ | `web/js/cron-text.js` |
| 9.30 | Run detail card labels go through `t()` (stage / step / backend) instead of hard-coded English | ✅ | `web/js/pages/run-detail.js` |
| 9.31 | Skeletons mimic the target layout: table pages (4 cards + header + 6 rows × 4 columns) / card pages (6 cards) | ✅ | `web/js/components.js: PageSkeleton` |
| 9.32 | Mobile ☰ / ⋯ 44×44, account chip 34px; narrow screens drop the role text and ellipsise the name | ✅ | `web/css/components.css` |
| 9.33 | Credential type `display` is unique site-wide (409), and historical duplicates get the technical name appended in the dropdown | ✅ | `clearflight/services/credentials.py: _assert_display_free` |
| 9.34 | The top-bar dot reports reachability only (`Connected` / `Service unreachable`); which engine executes a step (ansible or built-in) is an operator concern, reported on the Operations page | ✅ | `web/js/app.js: paintStatus`, `web/js/pages/ops.js` |

### 9.1 UI/UX review gate (2.5.0)

Layout problems raise no exception, so 867 green backend tests and 12 page smoke tests still leave "the
theme button drawn outside the viewport". 2.5.0 therefore turned the walkthrough report's **geometry
numbers** into assertions (`tests/test_uiux_250.py`):

| Assertion | Threshold | Guards against |
| --- | --- | --- |
| Top-bar `scrollWidth - clientWidth` at 19 widths | ≤ 0, and no `.topbar__wide` child overflowing | UI-01: `.select{width:100%}` resolving to 155px inside a block parent |
| The last drawer item's `bottom` after scrolling at 390×667 | ≤ 667, with the drawer top flush with the top bar | UI-02: a non-scrolling drawer plus a 70px gap |
| The right edge of the account table's "⋯" button | ≤ viewport width, height ≥28px | UI-03: the action column off-screen |
| Truncated leaf nodes without a `title` | 0 | UI-08 |
| Body / secondary text contrast | ≥4.5:1 (large text ≥3:1), gradient backgrounds skipped rather than guessed | UI-07 |
| SSE first byte | < 1s, and the first packet is `: connected` | UI-05: response headers held 15s by keepalive |
| `plaintext` counts | ≥0 and `total - encrypted` | UI-06: numerator and denominator on different bases |

### 9.2 Closing out the retest (2.5.1)

The 2.5.0 retest found 4 "partially fixed" and 1 unfixed, of which the 1024px top-bar overflow remained a
release blocker. The root cause was not "the breakpoint is 60px off" but that **a breakpoint is a guess**:
at the same 1024px Chinese fits and English overflows by 36px, and a longer application name breaks it
too. 2.5.1 switched to measurement (`fitTopbar()` comparing the right edge with the padding box), and
`tests/test_uiux_251.py` verifies 19 widths from 360 to 1200 in both languages, covering:

| Assertion | Guards against |
| --- | --- |
| 19 widths × Chinese/English, right-edge overflow ≤0.5px, inline and "⋯" mutually exclusive | UI-01 / N2: breakpoints as guesses |
| The inline group returning after the window grows | A "one-way lock" introduced by the fix |
| No full English sentences such as `All stages succeeded` / `Every day at` on the Chinese UI | UI-11: raw English in three data areas |
| No `Stage` / `Step` / `Backend` in run-detail card labels | UI-11 |
| "My roles" rendering `.role-tag`, "Scheduler" rendering `.badge` plus the last check | UI-12: words in stat cards |
| ☰ / ⋯ ≥44×44, chip ≥32px | UI-17 |
| A second type with the same `display` returns 409; the dropdown has no duplicates | N1 |
| Table-page skeleton: 4 cards + ≥6 rows × ≥3 columns; card page: 6 cards | N3 |

Conventions (read before changing the UI):

- Any new control on the right of the top bar ships both an inline and a "⋯" DOM, with CSS choosing which
  shows — do not re-layout in `resize`, which loses focus and aria state.
- The drawer is a `position: fixed` scroll container using `dvh`, not `vh` (a collapsing mobile address
  bar makes `vh` over-count).
- Colours come only from `tokens.css`. Body text may not fall below 4.5:1; run
  `tests/test_uiux_250.py` after adding a colour.
- Tables that need horizontal overflow go inside `.table-wrap`, and `polish.js` adds the swipe hint.

---

## 10. No CLI

`python -m clearflight` only starts the service (`--host` / `--port` / `--config`). The historical
`af <subcommand>` was removed in 2.2.0: validation, runs, logs, inputs, credentials, and cleanup all
happen in the UI through the same HTTP API. For scripting, call the API with an application client token
(see "Automation integration").

**Account operations** that used to be command-line only (create / reset password / disable / delete) came
back to the UI in 2.3.0: see the Accounts page (`web/js/pages/accounts.js`, system admin only). The
principle: **operational capability needs a UI entry point, and defaults to system admin only** — do not
fill gaps by writing another CLI.

---

## 11. Engineering quality

| # | Item | Status | Notes |
| --- | --- | --- | --- |
| 11.1 | Automated tests | ✅ | 1,581 cases across 113 test files, including browser smoke, geometry gates and the i18n copy gates. CI runs them in two jobs against a real PostgreSQL 16 — the service layer on 3.10 and 3.11, the browser suites on 3.11 — so a red run reproduces locally with the same command. The browser layers are timing-sensitive (a gate has to park before the case continues, a layout is measured under load), which is why they have a job of their own |
| 11.2 | Migrations and checksum verification | ✅ | 6 versions (m0001–m0006); a database that disagrees with the code refuses to start |
| 11.3 | Permission boundary tests | ✅ | `tests/test_users.py`, `test_tenant_auth.py` |
| 11.4 | CI (tests + syntax check on push) | ✅ | `.github/workflows/test.yml`: lint + service layer + browser suites, on a PostgreSQL 16 service container |
| 11.5 | Code style (ruff / eslint / formatter) | ⚠️ | flake8 (`--max-line-length=110`) runs in CI; no ruff/eslint configuration yet |
| 11.6 | Dependency pinning | ✅ | `requirements.lock` pins the tested set; `requirements.txt` keeps intent and minimums |

---

## Appendix A. Handled in the 2.4 review round (2026-10-20)

| # | Problem | Location | Resolution |
| --- | --- | --- | --- |
| A1 | The audit actor came from the forgeable `X-af-actor` header | `clearflight/api/app.py: _audit` | Now uses `principal.username` from the middleware; covered by `test_security.py` (a forged header has no effect) |
| A2 | The rate-limit key was `client.client.host`, shared site-wide behind a proxy | `clearflight/api/deps.py: client_key` | Login got two-layer limiting (60/min per IP + 10/min per IP+username); `CLEARFLIGHT_TRUST_PROXY` takes the first XFF hop |
| A3 | `DELETE /releases/{id}` remained, so a release could be deleted | `clearflight/api/routers/releases.py` | Route / service / repository / front-end api all removed; `DELETE` now returns 405 |
| A4 | On an empty database, anyone who can reach the port is admin | `clearflight/api/app.py` | **Not done** — a public deployment must require an account before it is exposed |
| B1 | A failed workflow fetch silently blanked the list | `web/js/pages/runs.js` | Keep the last cache plus a toast explaining why |
| B2 | A failed step-status correction was swallowed silently | `web/js/pages/run-detail.js` | First failure logs `console.warn` (once, not per frame) |
| B3 | i18n entries drift from the source | `web/js/i18n/` | New `tests/test_i18n.py`: coverage, entry counts in both dictionaries, empty translations |
| B4 | The member list was visible to every member | `clearflight/api/routers/applications.py` | Tightened to that application's admin; a developer sees "admin permission required" |
| B5 | The password policy was length only | `clearflight/services/users.py: _check_password` | Added common weak passwords, all-digit, repeated characters, and username containment; the registration page hints at the same |
| B6 | `except Exception: pass` on critical paths | `clearflight/logstore.py`, `clearflight/events.py`, `clearflight/backend_local.py` | Rotation failures / subscriber errors / audit write failures now warn; log callbacks moved to debug |

**Remaining work**, deliberately unscheduled: requiring an account for public deployment, the
proxy trust chain, whole-database backup, CI / lint on every commit, multiple instances, per-application
quotas, and component version history.

**Python-step guard hardening** (backlog, not implemented): the audit hook is a Python-level refusal,
so these gaps remain around `clearflight_python_script`:

- cross-process operations: `os.kill` / `os.killpg` / `os.pidfd_open`, `os.setpriority` and
  `resource.prlimit` can affect other same-uid processes (including concurrent steps); restrict them
  to the script's own pid (`os.kill` and `resource.prlimit` emit audit events, the others need wrappers);
- native-code bypasses: `cffi`'s `ffi.dlopen()` does not emit `ctypes.dlopen`, and importing an
  extension module (`importlib` loading a `.so` from a writable root) only emits `import`, so both
  slip past `allow_native: false`;
- `_posixsubprocess.fork_exec` called directly bypasses the `subprocess.Popen` audit event when
  `allow_subprocess: false`;
- `os.setxattr` / `os.removexattr` are not in the guarded path events;
- C extensions (`sqlite3`, `multiprocessing.shared_memory` writing `/dev/shm`) are invisible to the
  audit hook — only the read-only mount namespace and the writable roots constrain them;
- the OS layer would carry the real guarantee: seccomp (no `kill` other than self, `prlimit64`,
  `setpriority`, `ptrace`, `process_vm_readv`, `pidfd_*`, `mknod`, `setxattr`, `keyctl`, `bpf`,
  `mount`, `unshare`), cgroup v2 for memory/pids/cpu, a uid or user namespace per step, `hidepid=2`
  on `/proc`, private `/dev/shm` and `/tmp`, and stripping `CLEARFLIGHT_ARTIFACT_*` from subprocess
  environments. Note that with `allow_subprocess: true` (the default) a child interpreter has no
  audit hook at all, and the in-process `Guard` itself can be found through `gc` introspection.

---

## Appendix B. Deliberately not done

| Item | Decision | Reason |
| --- | --- | --- |
| Custom roles / permission table | Not doing | Two roles suffice; another layer of abstraction would mean three tables to answer "who can do what" |
| A front-end build chain (Vite/React) | Not doing | Zero-build is a deliberate trade-off, and the current size remains maintainable |
| Shared artifacts / workspaces across machines | Not doing (deferred) | State can be shared, but `runs/` and `workspaces/` are still local paths; this needs object storage |
| Deleting release-evidence rows one by one | Not doing | An audit record can only be cancelled, never deleted; disk cleanup belongs to retention |
