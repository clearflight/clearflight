# Credentials and secrets

> How credentials are declared, bound, encrypted and redacted. Extracted from
> `README.md` in 3.3.0.

---

## Credential management

The model is ported from **AWX / Ansible Tower**: a **credential type** defines "which fields exist,
which are secret, how they are injected", and a **credential** is one instance holding concrete
values. Secrets are encrypted with Fernet before storage; the API, logs, and artifacts only ever show
`$encrypted$` or `********`.

```yaml
# Declarable on workflow / stage / step; the inner one overrides the outer
credentials: [ops-api, ops-ssh]
```

### Three levels of binding and their precedence

`step.credentials` > `stage.credentials` > `workflow.credentials`, merged by name with the inner one
winning. At run start a **preflight check** runs: any credential missing or lacking a required field
fails the run immediately, without starting a single stage (no wasted run).

### Referencing fields directly (`cred.<name>.<field>`)

Besides mapping fields to env / extra_vars through injectors, YAML can reference any field of any
declared credential directly — the decrypted plaintext is exposed as the `cred` variable, with field
ids as defined by the type (`basic` means `user` / `password`):

```yaml
credentials: [demo-api]

stages:
  - name: login
    steps:
      - name: call
        module: shell
        args:
          cmd: 'login -u "{{ cred.demo-api.user }}" -p "{{ cred.demo-api.password }}"'
```

- **Dot syntax does not work when the credential name contains `-`** (Jinja parses `demo-api` as a
  subtraction). Either form works:
  - brackets: `{{ cred['demo-api'].user }}`
  - or the system-provided underscore alias: `{{ cred.demo_api.user }}`
- `cred` only exposes credentials **explicitly declared in `credentials:`** (minimal surface), and
  secret fields are still redacted — logs and artifacts keep showing `********`.
- When same-named credentials conflict, the binding precedence decides (consistent with env /
  extra_vars override semantics).

## Personal credentials

An application credential is a **service account**: a Jira bot, a deploy key, a registry
robot. Some tokens cannot be shared that way — a Jenkins or Jira token is issued to a person,
carries that person's permissions, and expires when they leave. Those are **personal
credentials**: stored against the person, resolved only for a run that person started (or a
schedule they own), and invisible to every other member and to administrators.

```yaml
credentials: [ops-api]              # the team's service account, unchanged
user_credentials: [jenkins, jira]   # the initiator's own tokens, by type name

stages:
  - name: deploy
    steps:
      - name: comment
        module: shell
        user_credentials: [jira]    # step-level, same precedence as `credentials`
        args: { cmd: 'jira issue comment FOO-1 -b "deployed {{ component }}"' }
```

### The name of a personal credential is its type

A personal credential has **no name of its own**: it is called after its type (`api`, `jira`,
`jenkins-scp`), and the name field is not editable when you add one. The reason is coordination,
not brevity. `user_credentials:` is a contract between the workflow author and every person who
may run it, and free-form names break it in a way that only shows up at 2am: the workflow asks
for `jira`, one person stored `jira`, the next stored `my-jira-token`, and the run is refused for
everyone who guessed differently. Sharing the type vocabulary removes the guess.

Two consequences, both intentional:

- **One credential per person per type.** A second save for the same type replaces the token
  instead of creating a sibling — you are rotating your token, not registering a second identity.
  Two identities on one system are two types (`jira-prod` / `jira-staging`), not two rows of
  one type.
- **Define a type per external system.** With the built-in `api` type every token is called
  `api`: it works, but it says nothing in a YAML diff. Creating a `jira` type (fields
  `api_url`, secret `api_token`) gives a name that is shared by everyone *and* readable. This is
  the recommended setup, and the reason `credential types` has a UI at all.

The application-level `credentials:` list keeps free-form names — those are the team's service
accounts and the application administrator owns the naming. Keep the two vocabularies apart: an
application credential named `api` would collide with the personal `api` in any step that
declares both.

### Rules that matter more than the syntax

- **No fallback.** If the initiator has not configured `jira`, the run fails at preflight with
  "Personal credential not configured: jira (owner: alice)". Falling back to the team's service
  account would record a person's action under a robot's name, which destroys the audit value
  the feature exists to provide. When the person does have rows, the message lists the names
  they do have, because the usual cause is a workflow asking for `jira` while the person
  configured `api`.
- **A name is one or the other.** Declaring the same name under `credentials` and
  `user_credentials` is a validation error, at any level. "Personal wins" would be a guess
  about whose identity the run used, and it would be a silent one.
- **The two keys merge the same way.** `step > stage > workflow`, later declaration wins; the
  value lands in the same `cred.<name>.<field>` and injector machinery, so nothing downstream
  changes.

### Who is "the user" of a run

| Run started by | Personal credentials resolve against |
|---|---|
| A signed-in person (UI / session token) | That account |
| A schedule | The schedule's creator (`schedules.owner_user_id`), shown on the page as "Runs as …" |
| An operator token / CLI / anonymous | **Nothing** — the run is refused if the workflow declares any |

The third row is deliberate: an operational token that inherits personal credentials means one
leaked string yields everybody's Jira and Jenkins access. A schedule whose owner is deleted,
disabled, or removed from the application is paused with the reason on the row instead of
failing silently at 2am.

### Managing them

"My credentials" (in the sidebar, under **Personal**) is the only place a person's tokens are
listed: type, expiry, last use. Adding one asks for a **type** and the fields it declares --
there is no name field, because the name follows the type. If you already have a credential of
that type, the dialog says so before you type anything: saving replaces its token rather than
creating a second row. Secret fields stay `$encrypted$`; there is still no reveal path. An expiry date is a reminder, not an enforcement date: an expired token is
refused at preflight with a message, and a token that still works past its stated date keeps
working until its issuer revokes it.

An administrator can **delete** a personal credential
(`DELETE /api/v1/credentials/users/{username}/{name}`, system admin) for offboarding or a leak,
and cannot read it. There is no endpoint anywhere that returns a personal credential's value.

The Run dialog checks the workflow's `user_credentials` before starting and names what is
missing or expired, so the failure happens in the dialog rather than after the queue. The
server still enforces the same rule — the dialog is a convenience, not the boundary.

> **Residual risk, stated plainly.** Workflows are code written by application authors. An
> application administrator can write a step that sends `{{ cred.jira.api_token }}` to a server
> they control and ask a developer to run it. The mitigation is visibility, not prevention: the
> Run dialog lists the personal credentials a run will use, and the run's preflight log records
> `jira ← user:alice`. Treat "who may author workflows" as a trust boundary.

### Built-in credential types

| Type | Fields (bold = secret) | Injected `extra_vars` | Injected environment variables |
|---|---|---|---|
| `basic` | `user`, **`password`** | (none; reference with `{{ cred.name.user }}`) | `CLEARFLIGHT_BASIC_USER` / `CLEARFLIGHT_BASIC_PASSWORD` |
| `vault` | `vault_id`, **`vault_password`** | `vault_id` / `vault_password` | `CLEARFLIGHT_VAULT_ID` / `CLEARFLIGHT_VAULT_PASSWORD` |
| `scm` | `username`, **`password`**, **`ssh_key_data`** | `scm_username` / `scm_password` | `CLEARFLIGHT_SCM_USERNAME` / `CLEARFLIGHT_SCM_PASSWORD` |
| `cloud` | `client_id`, **`client_secret`**, `tenant` | `cloud_client_id` / `cloud_client_secret` / `cloud_tenant` | `CLEARFLIGHT_CLOUD_CLIENT_ID` / `CLEARFLIGHT_CLOUD_CLIENT_SECRET` / `CLEARFLIGHT_CLOUD_TENANT` |
| `api` | `api_url`, **`api_token`**, `header_name` | `api_url` / `api_token` / `api_header_name` | `CLEARFLIGHT_API_URL` / `CLEARFLIGHT_API_TOKEN` / `CLEARFLIGHT_API_HEADER` |

**Built-in types never write to disk.** Multi-line values such as private keys are only encrypted in
the database; when a file path is genuinely needed, the workflow writes a temporary file itself
(`umask 077`, delete it afterwards):

```yaml
- module: shell
  args:
    cmd: |
      umask 077
      printf '%s\n' '{{ cred.prod_scm.ssh_key_data }}' > "$PWD/.ssh_key"
      GIT_SSH_COMMAND="ssh -i $PWD/.ssh_key -o StrictHostKeyChecking=no" git clone ...
      rm -f "$PWD/.ssh_key"
```

The reason: once a private key lands on disk there is another path for it to be `cp`'d into the
workspace and collected by `artifacts:`, and value-based redaction cannot cover that path (a single
`base64` changes the value). The old `ssh` type (writing the PEM to a `0600` temp file plus
`CLEARFLIGHT_SSH_KEY_FILE`) is retired; if an old database still has that type and still references it,
startup strips its file injection and logs a warning.

Built-in types (`af0000000002`–`af0000000006`) are **immutable and undeletable**; startup compares
their fields and repairs them (`ensure_seeded`). You can also create a `custom` type, declaring fields
with `inputs` and injection with `injectors`:

```yaml
inputs:
  fields:
    - {id: token, label: Token, type: string, secret: true}
  required: [token]
injectors:
  env:        {MY_TOKEN: "{{ token }}"}          # inject an environment variable
  extra_vars: {my_token: "{{ token }}"}          # inject a jinja2 variable
  file:       {template.key: "{{ token }}"}      # write a 0600 file, addressed as {{ clearflight.filename.template_key }}
```

### Encryption

- `CLEARFLIGHT_SECRET_KEY` may be a valid Fernet key or any passphrase (PBKDF2-HMAC-SHA256 derivation
  with a fixed salt, so replicas agree).
- When unset, a key is generated and written to `<data_dir>/secret.key`; **multi-replica deployments
  must configure the same `CLEARFLIGHT_SECRET_KEY` explicitly**.
- `cryptography` is an **optional dependency**: without it values are stored in plaintext and a warning
  appears on `/api/v1/credentials/status` and at the top of the UI; functionality is unaffected.
- Rotating the key: change `CLEARFLIGHT_SECRET_KEY` (or replace `<data_dir>/secret.key`) and restart.
  Old ciphertext **fails loudly** because the `key_id` fingerprint no longer matches, naming the old
  `key_id` — never silent corruption. For a bulk re-encryption, `CredentialService.rekey(new_key,
  old_key)` re-encrypts every row (both keys passed explicitly, so the old one still opens the old
  ciphertext) and writes a `credential.rekey` audit entry; it is a service method, not an HTTP route.

### Two keys, two jobs

Encryption and token signing use **different** keys, and that is deliberate:

| Key | Variable | File | Job |
| --- | --- | --- | --- |
| Credential key | `CLEARFLIGHT_SECRET_KEY` | `<data_dir>/secret.key` | Encrypts credential values at rest (Fernet, or PBKDF2 over a passphrase) |
| Token key | `CLEARFLIGHT_CLIENT_TOKEN_KEY` | `<data_dir>/client_token.key` | HMAC signature of application API tokens (`cfc1.…`) |

`deploy/gen_keys.py` is the one place that produces them (a script rather than magic inside the
installer, so the procedure can be read, repeated and audited). It is Python rather than shell so
the Windows installer runs the same code instead of a translation of it:

```bash
python3 deploy/gen_keys.py                   # print both keys, e.g. for a secret manager
python3 deploy/gen_keys.py --write           # write what /etc/clearflight/env is missing
python3 deploy/gen_keys.py --write --force   # rotation: replace both
```

On Windows the same file is used with `--format cmd` when the values go into a shell:

```bat
python deploy\gen_keys.py --format cmd      rem set CLEARFLIGHT_SECRET_KEY=...
```

`--write` keeps a key that is already set (so `install.sh` can call it on every run, and a rerun
never rotates a key that ciphertext depends on); a key that is missing from the environment but
present under `<data_dir>` is **adopted** rather than regenerated — naming fresh bytes there would
orphan every stored credential. `--force` is the only way to change one. It prints a SHA-256
fingerprint instead of the value, which is enough to check that two replicas agree.

They are not interchangeable. A single shared key would mean that a deployment without
`cryptography` — the plain-mode case, where there is no credential key at all — also had no token
key; the old behaviour then signed with a public constant, and anyone could mint a token. The token
key therefore has no fallback branch: it is random bytes used as an HMAC secret, produced with the
standard library on first use and written `0600`.

- **Single instance**: leaving it unset is fine; `<data_dir>/client_token.key` appears on first use.
- **Multiple replicas or workers**: set `CLEARFLIGHT_CLIENT_TOKEN_KEY` explicitly, to the same value
  everywhere. Otherwise each process generates its own key and a token issued by one is rejected by
  another — intermittent 401s that look like a client bug. The boot handshake reports
  `settings.client_token_key_source` as `env` / `file` / `generated`, so a mismatch is visible
  without guesswork.
- **Rotating** the token key invalidates every issued token at once, with nothing to migrate: tokens
  live one hour, so the cost is a single reissue. The credential key is the opposite — rotate it and
  old ciphertext fails loudly on a `key_id` mismatch until `rekey()` re-encrypts.

### Redaction and on-disk protection

Decryption happens only in service-layer memory. At run start every secret used by the run is
registered in a **run-scoped redaction table**, and the single log write point
(`logstore.append_many`) replaces them with `********`; a step's `stdout` / `stderr` / `args_json` /
`result_json` / `register` delta and the audit params of `run.create` go through the same redaction.
The table is released as soon as the run ends.

Trickier is that **ansible-runner writes variables to disk** (`<run_dir>/ansible/<step>/env/envvars`,
`artifacts/*/command`). Two lines of defence:

1. **`suppress_env_files=True`** — variables reach ansible through the process environment only, with
   no plaintext `env/*` files.
2. **`_scrub_pdd()`** — after each step, scan `<pdd>/artifacts/**/command`, drop
   `CLEARFLIGHT_CRED_REF_*` and any env entry containing a secret, replace secrets inside command
   arguments with `********`, and delete any leftover `env/envvars|extravars`.

> Plaintext exists only in: service-layer memory, the ansible child process's memory, and a transient
> copy under `<pdd>/artifacts` (wiped as soon as the step ends).

Verified invariants (see `tests/test_credentials.py::TestNoPlaintextOnDisk`):

- No credential plaintext is findable in the run directory (recursive scan of every file)
- No `env/envvars` file is produced
- `step_runs` `args` / `result` / `stdout` / `stderr` contain no plaintext
- Redaction does not remove functionality: `extra_vars` still render correctly into the step

### Managing them in the UI

The "System → Credentials" page covers it: the type list, creating/editing/deleting instances, and
one banner that appears **only when secret values would be stored in plaintext**. Encryption is the
expected state, so it draws nothing: the mode, the key source and the `key_id` fingerprint are
deployment detail no one acting on this page can change, and this is not a diagnostics view. A row
still carries the `key_id` it was encrypted with, which is how a half-finished rotation is spotted.
Secrets always show
`$encrypted$`, and no button turns that back into plaintext: `CredentialService.reveal()` exists for
troubleshooting and writes an audit entry, but the HTTP layer deliberately has no route for it.
Personal tokens are not on this page at all — they live under **Personal → My credentials**, because
they belong to a person rather than to the application.

Low-frequency operations such as key rotation (`keygen` + `rekey`) are not commands: change
`CLEARFLIGHT_SECRET_KEY` and restart, and old ciphertext fails loudly on a `key_id` mismatch rather
than silently (see `docs/UPGRADE.md`).

---
