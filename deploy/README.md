# Deployment

Four scenarios: **a quick local trial**, **single-node production (systemd)**, **Windows
(trial / workstation)**, and **behind a reverse proxy**.

---

## 1. Quick local trial (30 seconds)

```bash
./start.sh            # defaults to 127.0.0.1:8899
```

```bat
start.bat             rem Windows: the same thing
```

`start.sh` / `start.bat` do three things: check the dependencies, `pip install -r requirements.txt` when
something is missing, and run `python -m clearflight`. Data lands in `./var`, travelling with the
project directory.

Fine for looking at the features, not for running long term (no start on boot, no service user,
no log rotation).

---

## 2. Single-node production (systemd, recommended)

```bash
sudo ./deploy/install.sh
```

What the script does:

| Step | What |
| --- | --- |
| 1 | Install the system dependencies (python3 + venv, rsync, curl) |
| 2 | rsync the code to `/opt/clearflight` (excluding `var/`, logs, `.venv`) |
| 3 | Create the venv and install `requirements.txt` |
| 4 | Create `/var/lib/clearflight` (0750), create the shared runtime group/user `clearflight-runner` (per-application accounts `cf-<app_id>` are created lazily on first run), write `/etc/clearflight/env` (0600) and generate its two keys with `deploy/gen_keys.py` |
| 5 | Install `clearflight.service` and `enable` it |
| 6 | Start it and poll `/api/v1/system/health` until it reports healthy |

**Idempotent**: running it again only updates the code and the dependencies, and never overwrites
an existing `env` (the key stays).

### Variables you can change at install time

```bash
sudo APP_DIR=/opt/clearflight DATA_DIR=/data/clearflight PORT=8080 ./deploy/install.sh
```

### Configuration file

`/etc/clearflight/env` (0600, root only):

| Variable | Meaning |
| --- | --- |
| `CLEARFLIGHT_DATA_DIR` | Data directory (run directory + workspace + logs; **the database is no longer stored here**) |
| `CLEARFLIGHT_DB_URL` | PostgreSQL connection string; the installer writes one line for you — edit it to point at a managed database |
| `CLEARFLIGHT_SECRET_KEY` | Master key for credential encryption. **Lose it and the existing credentials can never be decrypted**; back it up separately |
| `CLEARFLIGHT_CLIENT_TOKEN_KEY` | Signing key for application API client tokens (`cfc1.…`). Independent of the credential key; **must be the same on every replica**, otherwise one replica rejects tokens another just issued |
| `CLEARFLIGHT_AUTH_TOKEN` | The operations token; mandatory when the service is reachable by others |
| `CLEARFLIGHT_BACKEND` | `auto` / `ansible` / `local` |
| `CLEARFLIGHT_DEMOTE` | Whether to drop privileges before executing (true by default; needs the service started as root) |
| `CLEARFLIGHT_SCHEDULER_ENABLED` | The schedule scheduler; with several replicas, only one instance should have it on |
| `CLEARFLIGHT_ARTIFACT_STORE` | Artifact object store: `local` (default) or `gcs` (Google Cloud Storage) |
| `CLEARFLIGHT_GCS_BUCKET` | The GCS bucket artifacts are uploaded to when `CLEARFLIGHT_ARTIFACT_STORE=gcs` |
| `CLEARFLIGHT_GCS_PREFIX` | Optional prefix inside the bucket (default: none — objects land under `artifacts/<run>/…`) |
| `CLEARFLIGHT_APP_UID_RECONCILE_INTERVAL` | Seconds between per-application account reconciliation passes (default 60; `0` disables). Every instance creates missing `cf-<app_id>` accounts, repairs UID mismatches after an application is deleted and recreated, and removes accounts left by deleted applications; a pass also runs at startup |
| `CLEARFLIGHT_PRE_START_SCRIPT` | Optional path to a pre-start hook (default `/etc/clearflight/pre-start.sh`); sourced (`.`) by `start.sh` before the service starts |

After editing, `systemctl restart clearflight`.

### Artifact object store

Artifacts are files a workflow declares with `artifacts:` (build outputs, reports, logs).
By default they live on the local disk under `$CLEARFLIGHT_DATA_DIR/runs/<run>/artifacts`.
Set `CLEARFLIGHT_ARTIFACT_STORE=gcs` to move the bytes to a Google Cloud Storage bucket
instead — the metadata rows stay in PostgreSQL either way.

```bash
CLEARFLIGHT_ARTIFACT_STORE=gcs
CLEARFLIGHT_GCS_BUCKET=my-artifacts          # bucket name (no gs://)
#CLEARFLIGHT_GCS_PREFIX=prod                  # optional: objects land under prod/artifacts/<run>/…
```

- **Upload**: each collected file is copied to the bucket when the step/stage finishes.
  A failed upload skips that file (and logs it) rather than recording metadata whose bytes
  are missing — the artifact list never points at a file that is not there.
- **Download / preview**: the service streams the object back through the application
  (run ownership is checked), so the bucket stays private and no URL signing IAM is needed.
- **Local copy**: a copy is kept under the data directory as a read cache; it is **not** the
  source of truth once `gcs` is selected.
- **Credentials**: Application Default Credentials — set `GOOGLE_APPLICATION_CREDENTIALS` to
  a service-account JSON file, or rely on GCE metadata / GKE Workload Identity. Nothing
  credential-shaped is read from `clearflight`'s own config.

The bucket needs no public access; the service account only needs `storage.objects.create`,
`get` and `delete` on the bucket (or a narrower prefix).

### Multiple replicas

Several instances can share one deployment when they all point at the same PostgreSQL database and
use the same `CLEARFLIGHT_SECRET_KEY` and `CLEARFLIGHT_CLIENT_TOKEN_KEY`. Workflow snapshots,
run logs and run state are database rows, and each instance reconciles the local `cf-<app_id>`
accounts from `applications.runner_uid` at startup and periodically. For machines without a shared
disk configure `CLEARFLIGHT_ARTIFACT_STORE=gcs` and a bucket; a workspace missing on the executing
instance is rebuilt and its declared artifacts restored from that store. Undeclared temporary files
stay node-local. Keep `CLEARFLIGHT_SCHEDULER_ENABLED` on only one instance when schedule triggers
are used, and give every instance root privileges if `CLEARFLIGHT_DEMOTE` is enabled so it can
create and drop the per-application accounts.

### Pre-start hook

Every start path sources an **optional** hook before launching the service, so an
operator can bolt on environment-specific actions — a migration, a credential/secret
refresh, a cache warm-up, a health gate — without editing the shipped code. The hook
is **sourced** (`.`), not run as a subprocess, so `export` inside it reaches the
service process. The systemd unit runs `start.sh` as its `ExecStart`, and
`start_publish.sh` does the same for the platform/container entry point.

```bash
cat > /etc/clearflight/pre-start.sh <<'EOF'
#!/usr/bin/env bash
echo "pre-start: refreshing credentials…"
export CLEARFLIGHT_DB_URL="$(vault read -field=dsn secret/clearflight)"   # reaches the service
# curl --fail http://cache.local/warm || true                              # best-effort step
EOF

./start.sh        # hook is sourced, then the service starts
```

Rules (all deliberate, fail-closed):

| Situation | Result |
| --- | --- |
| No hook file | Start proceeds normally (nothing to do) |
| Hook file present | Sourced with `.` — `export` reaches the service; no `chmod +x` needed |
| Hook exits non-zero | The start is **aborted**; a broken hook is never silently ignored |

For a best-effort step inside the hook, append `|| true`. Point the hook at a
different file with `CLEARFLIGHT_PRE_START_SCRIPT` in `/etc/clearflight/env`.

The hook lives **outside** the deployed code on purpose: `install.sh` rsyncs with
`--delete`, so a file edited under `/opt/clearflight` would be wiped on the next
upgrade. `/etc/clearflight/pre-start.sh` survives upgrades.

> Note: the systemd unit sets `ExecStart=…/start.sh`, so the hook also runs on
> `systemctl start` / `restart`. `ExecStartPre` was deliberately **not** used — it runs
> a separate process whose `export`s never reach `ExecStart`.

### The two keys

`install.sh` does not invent secrets inline. `deploy/gen_keys.py` is the one place that generates
them, and `--help` there explains what each is for and where it is read.

```bash
python3 deploy/gen_keys.py --help                 # what the two keys are, and what breaks
python3 deploy/gen_keys.py --write                # fill in what /etc/clearflight/env is missing
python3 deploy/gen_keys.py --write --force        # rotation: replace both values
python3 deploy/gen_keys.py --write /tmp/env.test  # a different file
```

The same script runs on Windows (`python deploy\gen_keys.py --write %ProgramData%\clearflight\env`),
which is why it is Python: one implementation, two platforms, one set of tests. Use `--format cmd`
or `--format powershell` when the output is going into a shell rather than an env file.

`--write` is idempotent: a key that is already set and non-empty is kept, which is why
`install.sh` can call it on every run. A key that is missing from the env file but present under
`<data_dir>` is adopted instead of regenerated, so upgrading an older install cannot orphan stored
credentials. It prints a SHA-256 fingerprint rather than the value, so two replicas can be compared
without pasting a secret into a ticket.

| Key | Used for | If it is lost |
| --- | --- | --- |
| `CLEARFLIGHT_SECRET_KEY` | encrypting credential values at rest | existing credentials can never be decrypted |
| `CLEARFLIGHT_CLIENT_TOKEN_KEY` | signing API client tokens (`cfc1.…`) | tokens in flight die (one hour); nothing stored is affected |

Neither is required for the service to start: with both unset they are generated into
`<data_dir>/secret.key` and `<data_dir>/client_token.key` on first use. That is fine for a single
instance — replicas must share the values from the environment file, or one rejects the other's
tokens.

### Why the service runs as root

A step has to `setuid` down to the application's UID (`cf-<app_id>`) before it executes, and the run
directory has to be chowned to that account. Started as an ordinary user, `CLEARFLIGHT_DEMOTE` silently stops applying —
and then a workflow is arbitrary command execution as the service user, which is not acceptable in
production. The HTTP interface itself needs no root.

---

## 3. Windows (trial / workstation)

```bat
deploy\install.bat            rem install to %LOCALAPPDATA%\ClearFlight
deploy\install.bat /start     rem ... and start it in this window
```

What differs from Linux, and why:

| Area | On Windows |
| --- | --- |
| Privilege drop | **Not available.** There is no `setuid`, so `CLEARFLIGHT_DEMOTE=false` is written for you and every step runs as the account that started `start.bat`. Treat the machine as one where the workflows are allowed to run as that user |
| Service manager | None installed. `start.bat` is the supported way to run it; use Task Scheduler ("at log on") if it must always be up. A Windows service needs NSSM or `sc create` with a wrapper |
| Environment file | `%ProgramData%\clearflight\env`, or `%LOCALAPPDATA%\ClearFlight\env` when ProgramData is not writable. `start.bat` reads it and exports the values before starting Python, because there is no systemd `EnvironmentFile=` |
| Execution backend | `ansible-runner` has no Windows support; `CLEARFLIGHT_BACKEND=auto` therefore falls back to the built-in module executor |
| Code location | `robocopy` instead of `rsync`; same exclusions (`.git`, `.venv`, `var`, `logs`) |
| Keys | `deploy\gen_keys.py` — the same file as Linux, so the idempotent/adopt/rotate contract is identical |

Everything else — PostgreSQL, the API, the ledger, the workflow engine — is the same code. Point
`CLEARFLIGHT_DB_URL` at a PostgreSQL 15+ instance; `install.bat` writes a local default and says
so if `psql` is not on PATH.

Requirements: Python 3.9+ (with the `venv` module, included in the python.org installer) and
PostgreSQL 15+.

---

## 4. Behind a reverse proxy

Paste `deploy/nginx.conf.example` into `http {}` (or save it as `conf.d/*.conf`) and change the
domain.

Two points that must be kept:

1. **Turn buffering off for SSE**: `proxy_buffering off` + `proxy_read_timeout 1h`, otherwise the
   live log accumulates and never arrives.
2. **`access_log ... if=$clearflight_loggable`**: the URLs of `/events` and `/download` carry the
   session token and the application access key (EventSource cannot send headers), and the default
   `combined` format writes the full URL into the log. That `map` exists for exactly these two.

With another load balancer in front, set `CLEARFLIGHT_TRUST_PROXY=1`, or rate limiting treats every
request as the same IP.

---

## 5. Upgrading

```bash
cd /path/to/clearflight-src && git pull
sudo ./deploy/install.sh        # code + dependencies + restart; data and key untouched
```

**Changing a migration means rebuilding the database**: `schema_migrations` compares checksums and
refuses to start on a mismatch. There is one baseline migration (`m0001_initial`); editing it means
changing the table structure.

---

## 6. Backup

**Three** things to back up:

```bash
# 1) the database (all state lives here: runs, credentials, audit, release evidence)
pg_dump -Fc "$(grep -oP '(?<=^CLEARFLIGHT_DB_URL=).*' /etc/clearflight/env)" \
        -f clearflight-$(date +%F).dump

# 2) artifacts, workspaces and logs
tar czf clearflight-files-$(date +%F).tar.gz /var/lib/clearflight

# 3) the master key (store it separately, never next to the backup)
grep -E 'CLEARFLIGHT_(SECRET_KEY|CLIENT_TOKEN_KEY)' /etc/clearflight/env
```

The database and the local artifacts are a pair: restoring only the database gives evidence with
run records and no artifact files, restoring only the files gives the opposite.

Data without the key → every credential is unusable; key without the data → meaningless.

The token key protects nothing stored: losing it only invalidates tokens in flight (one hour of
life), and it can be rotated without touching the database.

---

## 7. Troubleshooting

| Symptom | Look here first |
| --- | --- |
| It will not start | `journalctl -u clearflight -n 50` |
| The page opens but the data never refreshes | Did the proxy turn `proxy_buffering` off for `/events` |
| Every request is 429 | `CLEARFLIGHT_TRUST_PROXY=1` is not set behind the proxy, so rate limiting counts everything as one IP |
| A step reports permission denied | The execution user and directory ownership: `ls -ld /var/lib/clearflight`; `CLEARFLIGHT_DEMOTE=false` is for debugging only |
| A custom module fails with "Permission denied" | The application account (`cf-<app_id>`, a member of the `clearflight-runner` runtime group) cannot read the file or traverse a directory above it: `runuser -u cf-<app_id> -- test -r /opt/clearflight/modules/<name>.py`. The module *list* in the UI is read by the root service, so it still looks healthy — `chown -R root:clearflight-runner /opt/clearflight/modules && chmod -R u=rwX,g=rX,o= /opt/clearflight/modules && chmod 750 /opt/clearflight` |
| A custom module fails with `[Errno 13] Permission denied: '/opt/clearflight/.venv/bin/python'` | Python modules run on the service venv, and the step user cannot reach it: `runuser -u cf-<app_id> -- /opt/clearflight/.venv/bin/python -c 'import sys'`. Fix with `chown -R root:clearflight-runner /opt/clearflight/.venv && chmod -R u=rwX,g=rX,o= /opt/clearflight/.venv` (recursion does not follow the venv's python symlink, so the system interpreter keeps its own mode) |
| No credential can be decrypted | `CLEARFLIGHT_SECRET_KEY` changed or was lost — use the one from the backup |
| A client token works on one replica and 401s on another | `CLEARFLIGHT_CLIENT_TOKEN_KEY` is unset or differs: each instance generated its own (`settings.client_token_key_source` shows `generated`) |
| Schedules never fire | Is `CLEARFLIGHT_SCHEDULER_ENABLED` true; check the effective settings on the System page |
