# Users, roles and permissions

> Accounts, application roles, registration, invitations and the zero-config
> initialisation path. Extracted from `README.md` in 3.3.0.

---

## Users and permissions

**A role is not a property of a person but of "person × application".** Globally there are only
accounts (username / password / disabled state), and permissions hang off the membership
(`application_members`): one person can be an admin in application A, a developer in B, and absent
entirely from C (seeing none of its resources).

Two roles, no custom roles, no permission table — the boundary is written in
`clearflight/services/users.py: PERMS`.

| Capability | Admin of that application | Developer of that application | Non-member |
| --- | --- | --- | --- |
| See that application's components / releases / runs / pipelines / **application credentials** | ✅ | ✅ | ❌ 403 |
| Start a release, start a run, cancel, rerun, submit gate inputs | ✅ | ✅ | ❌ |
| **Create / edit components, change pipeline bindings and the default pipeline** | ✅ | ❌ | ❌ |
| **Define the extra fields a component carries, and the fields a run is read by** (component templates / release evidence) | ✅ | ❌ | ❌ |
| **Add / change / delete application credentials** (release keys / SSH private keys / kubeconfig) | ✅ | ❌ | ❌ |
| **See / add / change / delete your own personal credentials** (Jenkins / Jira tokens) | ✅ own only | ✅ own only | ❌ |
| Delete runs (with logs and artifact files), run cleanup | ✅ | ❌ | ❌ |
| Manage members (add / change role / remove) | ✅ | ❌ | ❌ |
| Change the workflow repository, rotate the application access key | ✅ | ❌ | ❌ |
| Create a new application | Being an admin of any application is enough | ❌ | ❌ |

Personal credentials are deliberately **outside this table**: they belong to the account, not to
any application, so no role in any application grants access to somebody else's, and an
application administrator cannot read a member's token (only a system administrator can delete
one, for offboarding). See `docs/credentials.md → Personal credentials`.

"An operation not listed = signed in and a member of that application", which is why two roles do not
need a 40-line matrix to explain.

**Credential types (`credential-types`) are a global table**, belonging to no application — they decide
"how this kind of credential is parsed and injected into env / extra_vars / files". Changing a type
affects the credentials every tenant uses, so **writes are system-admin only** (reads stay at the
application-member level: a type is just schema + injection templates, with no secrets). If credentials
still reference the type when `inputs` / `injectors` change, a warn is logged and
`affected_credentials` is recorded in the audit.

**Why component writes need admin**: a component is the definition of "how this application releases" —
which pipeline it binds, which one is default, what the default version is. That is the rulebook of the
release tool, not someone's draft. A developer can release, read logs, and fill gates, but cannot change
the release definition; otherwise "the standard" is just a slogan. The permission to edit the component
yml sits here too: editing in the UI and hand-editing the file have the same effect.

**Why credential writes need admin**: credentials are the most sensitive thing in the application. A
developer can **use** a credential (start a run) but cannot **swap** it — otherwise anyone could replace
the release key with their own.

**Cross-application reads cannot see each other's run data**: `X-Application-ID` only takes effect when
you are a member of that application; runs, logs, context, artifacts, snapshots, gate forms, and the SSE
stream are all re-checked against the run's owner, and anything outside the current application is 404
(without distinguishing "does not exist" from "not yours", to prevent enumeration). The operations token
and system admins are not let through by default either — switch `X-Application-ID` to look at an
application.

### Registration and invitations

| Path | Who | Result |
| --- | --- | --- |
| **Register** | Anyone (the "Register" tab on the login page) | Creates an account + joins the `default` application + signs in. The **first** registrant becomes the `default` admin; later ones become developers |
| **Invite** | The application's admin (Members page) | Adds an **already registered** user to the application with a role. It does not set a password — that would be neither convenient nor safe |
| **Create account** | System admin (Accounts page) | Creates an account directly and picks which application / role. For people who cannot self-register (service accounts, colleagues locked out) |

When an application is created the creator automatically becomes its admin; "can I create an
application" is derived from "am I an admin somewhere".

Above application roles sits a **system admin** layer (`users.is_system_admin`) governing
platform-level, cross-application resources: the release standard template and the system-admin roster.
It is not an upgrade of an application role, and neither implies the other — a system admin need not be
a member of any application (direct cross-application access), and an application admin gains no system
privileges from that.

### Initialisation

When the database has no users at all, the service runs as an "anonymous admin" (so a local / POC
install is not blocked by the login page); once the first account exists it switches to requiring
sign-in, with no extra switch.

So **initialisation is opening the page and registering the first account** — that account becomes the
`default` application's admin. There is no "create an admin from the command line" step.

Two kinds of work live on two pages; do not mix them: the Members page (application admin) governs
**who belongs to this application and with what role**; the Accounts page (system admin) governs **the
account itself** — create, reset password, disable / enable, delete. The latter is cross-application,
hence system-admin only.

**Login**: `POST /api/v1/auth/login` → a session token (only its sha256 is stored). The browser keeps it
in the `HttpOnly` cookie (`clearflight_session`), which JavaScript cannot read; later requests carry it
automatically. `/auth/me` returns `apps: [{id, name, role}]`, which the front end uses for navigation
visibility and the application switcher. `CLEARFLIGHT_AUTH_TOKEN` (the operations token) still works and
counts as admin across tenants.

**Safeguards**: passwords use PBKDF2-HMAC-SHA256 (260k iterations, random salt), rejecting common weak
passwords, all-digit passwords, repeated characters, and passwords containing the username; login is
rate-limited in two layers (60/min per IP + 10/min per IP+username); every application keeps at least
one admin (the last one cannot be demoted or removed); you cannot remove yourself from an application;
the member list is visible only to that application's admin; a missing user and a wrong password return
the same sentence (anti-enumeration); changing a password or disabling an account revokes all of that
user's sessions immediately.

**Rate limiting behind a proxy**: by default the key is `request.client.host` — behind nginx / a gateway
every request shares one bucket. Setting `CLEARFLIGHT_TRUST_PROXY=1` switches to the first hop of
`X-Forwarded-For` (**only behind a trusted proxy**; otherwise the header can be forged, which is the
same as disabling rate limiting).

**Release evidence cannot be deleted**: only `POST /releases/{id}/cancel` (cancel a running release)
exists, no `DELETE`. It is an audit record and disk cleanup belongs to retention; the API
returns 405.

**SSE and downloads**: the session is an HttpOnly cookie, carried automatically by same-origin
`EventSource` and `<a download>` requests, so no token appears in any URL.

**Reverse proxies**: behind nginx / a gateway, the proxy often **rewrites or injects** its own
`Authorization` header (one gateway observed turning a 43-character session token into a 379-character
platform JWT). The browser path now uses cookies and is unaffected; machine callers can put the token in
`X-ClearFlight-Token` as a fallback. An unrecognised Bearer is treated as "no identity" — 401 when users
exist, anonymous when none do.

---
