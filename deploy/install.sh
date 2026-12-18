#!/usr/bin/env bash
#
# clearflight one-shot installer (Ubuntu / Debian / RHEL family)
#
#   install system deps -> deploy code + venv -> init data dir and secret -> install systemd -> start and self-check
#
# Idempotent: rerunning only updates code and dependencies, never touches existing data or secrets.
#
# Usage (from the repo root):
#   sudo ./deploy/install.sh
#   sudo PORT=8899 CLEARFLIGHT_AUTH_TOKEN=xxx ./deploy/install.sh
#
# Overridable variables:
#   APP_DIR=/opt/clearflight      where the code is installed
#   DATA_DIR=/var/lib/clearflight data (run dir / logs)
#   ENV_FILE=/etc/clearflight/env environment file (0600)
#   SERVICE_USER=root              who the service runs as (privilege drop needs root)
#   HOST=127.0.0.1  PORT=8899      listen address (exposed via nginx reverse proxy)
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/clearflight}"
DATA_DIR="${DATA_DIR:-/var/lib/clearflight}"
ENV_FILE="${ENV_FILE:-/etc/clearflight/env}"
UNIT_FILE="/etc/systemd/system/clearflight.service"
SERVICE_USER="${SERVICE_USER:-root}"
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8899}"
RUN_USER="${CLEARFLIGHT_RUN_USER:-clearflight-runner}"

log() { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
die() { printf '\033[1;31m!!\033[0m %s\n' "$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "Run as root (privilege drop needs root to start the service)"

SRC_DIR="$(cd "$(dirname "$0")/.." && pwd)"
[[ -f "$SRC_DIR/clearflight/__main__.py" ]] || die "$SRC_DIR does not look like the clearflight repo root"

# ---------------------------------------------------------------- 1 system deps
log "1/6 system dependencies"
if command -v apt-get >/dev/null 2>&1; then
  apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
    python3 python3-venv python3-pip rsync curl postgresql openjdk-17-jdk-headless maven
elif command -v dnf >/dev/null 2>&1; then
  dnf install -y -q python3 python3-pip rsync curl postgresql-server java-17-openjdk-headless maven
elif command -v yum >/dev/null 2>&1; then
  yum install -y -q python3 python3-pip rsync curl postgresql-server java-17-openjdk-headless maven
else
  die "Unknown package manager: install python3 (with venv) / rsync / curl manually"
fi
# The venv created below is later executed by the *step* user (resolve_interpreter runs a .py
# module on sys.executable). A pyenv under /root early in root's PATH would produce a venv that
# the step user cannot read; prefer the distro interpreter the package manager just installed.
if [[ -x /usr/bin/python3 ]]; then
  PYTHON_BIN=/usr/bin/python3
else
  PYTHON_BIN="$(command -v python3 || true)"
fi
[[ -n "$PYTHON_BIN" ]] || die "python3 not found"
"$PYTHON_BIN" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' \
  || die "Python 3.9+ required (current $("$PYTHON_BIN" -V 2>&1))"

# Stable toolchain path. Workflows refer to the JDK by absolute path
# (`env.JAVA_HOME: /opt/clearflight-tools/java`) because a step's shell is not a login shell:
# distro alternatives, sdkman's `.bashrc` export and $JAVA_HOME from the operator's terminal are
# all invisible there. Rather than have every workflow hardcode a distro-specific
# /usr/lib/jvm/java-17-openjdk-amd64, point one well-known directory at whatever is installed.
# Nothing here is copied -- these are symlinks, so a `dnf update` of the JDK stays in effect.
#
# Pick the *package-managed* JDK first: sdkman lives under $HOME (frequently 0700), and a link
# running through it resolves to "Permission denied" for $RUN_USER -- which surfaces much later
# as mvn's "JAVA_HOME is not defined correctly", with no mention of permissions.
mkdir -p /opt/clearflight-tools/bin
if [[ ! -e /opt/clearflight-tools/java ]]; then
  JAVA_ROOT=""
  for cand in /usr/lib/jvm/java-1*-openjdk* /usr/lib/jvm/jre-1*-openjdk*; do
    [[ -x "$cand/bin/javac" ]] && JAVA_ROOT="$cand" && break
  done
  if [[ -z "$JAVA_ROOT" ]] && command -v javac >/dev/null 2>&1; then
    # .../jdk/bin/javac -> .../jdk ; readlink -f resolves both alternatives and sdkman's `current`
    JAVA_ROOT="$(dirname "$(dirname "$(readlink -f "$(command -v javac)")")")"
  fi
  if [[ -n "$JAVA_ROOT" ]]; then
    ln -sfn "$JAVA_ROOT" /opt/clearflight-tools/java
    log "    linked /opt/clearflight-tools/java -> $JAVA_ROOT"
    if ! runuser -u "$RUN_USER" -- test -x /opt/clearflight-tools/java/bin/java; then
      log "    !! $RUN_USER cannot execute that JDK (is it under a 0700 home?). Steps will fail"
      log "       with 'JAVA_HOME is not defined correctly' -- install a system JDK and re-link."
    fi
  fi
fi
if [[ ! -e /opt/clearflight-tools/maven ]] && command -v mvn >/dev/null 2>&1; then
  MVN_ROOT="$(dirname "$(dirname "$(readlink -f "$(command -v mvn)")")")"
  ln -sfn "$MVN_ROOT" /opt/clearflight-tools/maven
  log "    linked /opt/clearflight-tools/maven -> $MVN_ROOT"
fi
for b in java javac jar javadoc; do
  [[ -x /opt/clearflight-tools/java/bin/$b ]] \
    && ln -sfn "/opt/clearflight-tools/java/bin/$b" "/opt/clearflight-tools/bin/$b"
done
for b in mvn mvnDebug; do
  [[ -x /opt/clearflight-tools/maven/bin/$b ]] \
    && ln -sfn "/opt/clearflight-tools/maven/bin/$b" "/opt/clearflight-tools/bin/$b"
done

# ---------------------------------------------------------------- 2 code
log "2/6 deploying code to $APP_DIR"
mkdir -p "$APP_DIR"
rsync -a --delete \
  --exclude 'var/' --exclude 'logs/' --exclude '*.log' \
  --exclude '.git/' --exclude '.venv/' --exclude '__pycache__/' \
  --exclude '.pytest_cache/' \
  "$SRC_DIR"/ "$APP_DIR"/

# ---------------------------------------------------------------- 3 deps
log "3/6 Python dependencies (venv)"
if [[ ! -x "$APP_DIR/.venv/bin/python" ]]; then
  "$PYTHON_BIN" -m venv "$APP_DIR/.venv"
fi
"$APP_DIR/.venv/bin/pip" install -q --upgrade pip
# The lock pins exact versions with hashes; --require-hashes makes a tampered or
# substituted wheel fail the install instead of running. requirements.txt (lower bounds)
# is the authoring file, never the install file.
"$APP_DIR/.venv/bin/pip" install -q --require-hashes -r "$APP_DIR/requirements.lock"

# ---------------------------------------------------------------- 4 data and secret
log "4/6 data directory and runtime config"
mkdir -p "$DATA_DIR" "$DATA_DIR/logs" "$DATA_DIR/runs" "$DATA_DIR/workspaces"
chmod 750 "$DATA_DIR"

if ! id "$RUN_USER" >/dev/null 2>&1; then
  useradd --system --create-home --shell /usr/sbin/nologin "$RUN_USER" \
    && log "    created run user $RUN_USER"
fi

# What the *step* user can reach. Steps do not run as root (privilege drop), so four things
# that "work in my shell" fail silently in a step -- each one only shows up as a non-zero exit
# code from a shell module, with no hint about permissions:
#   - docker.sock is root:docker 0660; it is deliberately NOT granted (see the note below);
#   - the demo project lives under the app dir, and `mvn package` writes target/ -- owner is root;
#   - a shared Maven repo (/tmp/clearflight-demo-m2 in the example workflow) must be writable, or
#     every run re-downloads into a read-only directory;
#   - custom modules under modules/ are *executed* by that user, not by the service: files need
#     `r` on every module and `x` on every directory above it. `mkdir -p` above inherits the
#     installer's umask, so `umask 027` leaves /opt/clearflight as 0750 and every custom module
#     fails with "Permission denied" -- while the module list in the UI still looks fine, because
#     that listing is read by the root service;
#   - a python module is started as `<app>/.venv/bin/python <module>`, so the step user must be
#     able to execute that interpreter *and* read its stdlib/site-packages. A venv created by
#     the installer is 0755/0750 at best and often 0700 under umask 077; the failure is
#     "[Errno 13] Permission denied: '/opt/clearflight/.venv/bin/python'" at exec time.
#
# Grant that access to the step user *only* (root:<run gid>, u=rwX,g=rX,o=). Plain `a+rX` would
# also publish the tree to every other local account, and a readable module is a runnable one:
# `python3 /opt/clearflight/modules/x.py` works for anybody with `r`, exec bit or not. That is
# not a privilege escalation (no setuid, and the module runs as whoever started it), but there
# is no reason to hand out the code either. Writer stays root: the group gets `rX`, never `w`.
# No automatic docker-group membership: on a host with docker.sock that is equivalent to
# root (mount the host filesystem, read anything), and every step would inherit it. If a
# workflow really has to talk to docker, add a dedicated account/group deliberately.
RUN_GID="$(id -g "$RUN_USER")"
# Steps run as $RUN_USER and chdir into workspaces under $DATA_DIR, so the run group needs
# traverse (x) on the data dir *and on every parent below it*: workspaces/, runs/ and logs/ are
# created by the service under its umask, and `umask 027` leaves them 0750 root:root -- a
# runner-owned workspace then still fails with `Permission denied: .../<run>/jenkins` because
# the runner cannot enter workspaces/. All four stay root-owned and 0750 (root + run group);
# nobody else can enter and the runner gets no write access to the parents.
for _d in "$DATA_DIR" "$DATA_DIR/logs" "$DATA_DIR/runs" "$DATA_DIR/workspaces" "$DATA_DIR/app-home"; do
  mkdir -p "$_d"
  chown root:"$RUN_GID" "$_d"
  chmod 750 "$_d"
done
chown root:"$RUN_GID" "$APP_DIR"
chmod 750 "$APP_DIR"          # root + the step user; nobody else may even traverse it
# The service (root) reads config.yaml; step accounts have no business reading it even if a
# future edit puts a secret in it.
[[ -f "$APP_DIR/config.yaml" ]] && chmod 600 "$APP_DIR/config.yaml"
if [[ -d "$APP_DIR/modules" ]]; then
  chown -R root:"$RUN_GID" "$APP_DIR/modules"
  chmod -R u=rwX,g=rX,o= "$APP_DIR/modules"
  # Prove it rather than assume it: the check runs as the step user, the way the engine does.
  SAMPLE_MODULE="$(find "$APP_DIR/modules" -maxdepth 1 -type f -name '*.py' -print -quit)"
  if [[ -n "$SAMPLE_MODULE" ]] && ! runuser -u "$RUN_USER" -- test -r "$SAMPLE_MODULE"; then
    log "    !! $RUN_USER cannot read $SAMPLE_MODULE -- custom modules will fail with"
    log "       'Permission denied'. Check every directory above it for a missing group read."
  fi
fi
# The venv is the module interpreter: `resolve_interpreter` runs a .py module on
# sys.executable, i.e. <app>/.venv/bin/python. Recursing here does not follow the symlinks a
# venv uses for its python binary, so /usr/bin/python3.x keeps its mode and owner; only the
# venv's own directories and files are regrouped.
if [[ -d "$APP_DIR/.venv" ]]; then
  chown -R root:"$RUN_GID" "$APP_DIR/.venv"
  chmod -R u=rwX,g=rX,o= "$APP_DIR/.venv"
  # `test -x` is not enough: an unreadable lib/ passes it and then dies inside python with
  # "failed to get the Python codec". Start the interpreter for real, as the step user.
  if ! runuser -u "$RUN_USER" -- "$APP_DIR/.venv/bin/python" -c "import sys" >/dev/null 2>&1; then
    log "    !! $RUN_USER cannot run $APP_DIR/.venv/bin/python -- python modules will fail"
    log "       with '[Errno 13] Permission denied'. Check group read on .venv and .venv/bin."
  fi
fi
[[ -d "$APP_DIR/demo" ]] && chown -R "$RUN_USER":"$RUN_USER" "$APP_DIR/demo"
M2_SHARED="${CLEARFLIGHT_DEMO_M2:-/tmp/clearflight-demo-m2}"
mkdir -p "$M2_SHARED" && chown "$RUN_USER":"$RUN_USER" "$M2_SHARED" \
  && chmod 2775 "$M2_SHARED" \
  && log "    Maven cache $M2_SHARED owned by $RUN_USER (group-writable for per-app accounts)"

# PostgreSQL: start the local cluster and make sure the role and database exist. A managed
# server is equally fine -- then skip this by setting CLEARFLIGHT_DB_URL yourself and leaving the
# cluster alone.
DB_URL=""
if command -v pg_isready >/dev/null 2>&1; then
  if command -v systemctl >/dev/null 2>&1 && [[ -d /run/systemd/system ]]; then
    systemctl enable --now postgresql >/dev/null 2>&1 || true
  elif command -v service >/dev/null 2>&1; then
    service postgresql start >/dev/null 2>&1 || true
  fi
  for _ in $(seq 1 20); do pg_isready -q && break; sleep 0.5; done
  if pg_isready -q; then
    DB_PASS="$(head -c 24 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 24)"
    if ! runuser -u postgres -- psql -tAc "SELECT 1 FROM pg_roles WHERE rolname='clearflight'" \
         | grep -q 1; then
      runuser -u postgres -- psql -c \
        "CREATE ROLE clearflight LOGIN PASSWORD '$DB_PASS'" >/dev/null
      log "    created PostgreSQL role clearflight"
    else
      # Existing role: keep its password. The operator already has it in $ENV_FILE.
      DB_PASS=""
      log "    PostgreSQL role clearflight already exists; keeping its password"
    fi
    if ! runuser -u postgres -- psql -tAc "SELECT 1 FROM pg_database WHERE datname='clearflight'" \
         | grep -q 1; then
      runuser -u postgres -- createdb -O clearflight clearflight
      log "    created PostgreSQL database clearflight"
    fi
    [[ -n "$DB_PASS" ]] && DB_URL="postgresql://clearflight:$DB_PASS@127.0.0.1:5432/clearflight"
  else
    log "    PostgreSQL is installed but not accepting connections; set CLEARFLIGHT_DB_URL by hand"
  fi
else
  log "    PostgreSQL client tools not found; install PostgreSQL and set CLEARFLIGHT_DB_URL"
fi

mkdir -p "$(dirname "$ENV_FILE")"
if [[ -f "$ENV_FILE" ]]; then
  log "    $ENV_FILE already exists, keeping the current config (secrets are not overwritten)"
else
  umask 077
  cat > "$ENV_FILE" <<EOF
# clearflight runtime config (0600, root only)
CLEARFLIGHT_DATA_DIR=$DATA_DIR

# PostgreSQL connection string. Created by this installer when the local cluster is reachable;
# point it at a managed server instead by editing this line.
${DB_URL:+CLEARFLIGHT_DB_URL=$DB_URL}

# Ops token: empty = auth disabled (local only). Must be set when exposed externally.
#CLEARFLIGHT_AUTH_TOKEN=

# Execution backend: auto (default, prefers ansible) / ansible / local
CLEARFLIGHT_BACKEND=auto

# Privilege drop: steps run under a non-root identity (needs the service started as root)
CLEARFLIGHT_DEMOTE=true
# One UID per application (database-assigned 2,000,000-2,999,999, account cf-<app_id>).
# $RUN_USER remains the shared read-only runtime group and the fallback when this is false.
CLEARFLIGHT_APP_UID_ISOLATION=true

# Schedule scheduler: enable on only one instance when running multiple replicas
CLEARFLIGHT_SCHEDULER_ENABLED=true

# Artifact object store: local (default) or gcs (Google Cloud Storage). With gcs the
# collected files are uploaded to the bucket and downloaded back through the service; a
# local copy is kept as a read cache. Credentials come from Application Default
# Credentials (GOOGLE_APPLICATION_CREDENTIALS / GCE metadata / Workload Identity).
#CLEARFLIGHT_ARTIFACT_STORE=local
#CLEARFLIGHT_GCS_BUCKET=my-artifacts
#CLEARFLIGHT_GCS_PREFIX=

# Optional pre-start hook: sourced (`.`) by start.sh / start_publish.sh before the
# service starts, so `export` inside it reaches the service process. A non-zero
# exit aborts the start (fail-closed).
#CLEARFLIGHT_PRE_START_SCRIPT=/etc/clearflight/pre-start.sh
EOF
  chmod 600 "$ENV_FILE"
  log "    wrote $ENV_FILE (configuration only)"
fi

# The two keys are not inlined here: `deploy/gen_keys.py` is the one place that generates them,
# documents what each is for, and only fills in what is missing -- so rerunning the installer
# never rotates a key that stored credentials depend on. `--help` there explains both keys.
# The venv interpreter is used because it has `cryptography` (a real Fernet key rather than a
# passphrase), and the script falls back to the standard library when it does not.
DATA_DIR="$DATA_DIR" \
  "$APP_DIR/.venv/bin/python" "$SRC_DIR/deploy/gen_keys.py" --write "$ENV_FILE"

# ---------------------------------------------------------------- 5 systemd
log "5/6 systemd unit"
# A systemctl binary does not mean systemd is running (common in containers): check /run/systemd/system
if [[ ! -d /run/systemd/system ]] || ! command -v systemctl >/dev/null 2>&1; then
  log "No systemd running in this environment (container?), skipping service installation"
  cat <<EOF

Start manually (both steps matter: load $ENV_FILE first, otherwise another auto-generated key
is used and no existing credential can be decrypted; then cd into the code dir, since \`-m clearflight\` needs the cwd):
  set -a; . $ENV_FILE; set +a
  cd $APP_DIR && .venv/bin/python -m clearflight --host $HOST --port $PORT

Config: $ENV_FILE
Data: $DATA_DIR
EOF
  exit 0
fi

sed -e "s#@APP_DIR@#$APP_DIR#g" \
    -e "s#@SERVICE_USER@#$SERVICE_USER#g" \
    -e "s#@ENV_FILE@#$ENV_FILE#g" \
    -e "s#@HOST@#$HOST#g" \
    -e "s#@PORT@#$PORT#g" \
    "$SRC_DIR/deploy/clearflight.service" > "$UNIT_FILE"
systemctl daemon-reload
systemctl enable clearflight >/dev/null 2>&1 || true

# ---------------------------------------------------------------- 6 start
log "6/6 starting and self-check"
systemctl restart clearflight
for i in $(seq 1 60); do
  if curl -fsS "http://$HOST:$PORT/api/v1/system/health" >/dev/null 2>&1; then
    log "Service ready: http://$HOST:$PORT"
    cat <<EOF

Common commands
  systemctl status clearflight
  journalctl -u clearflight -f
  Change config: $ENV_FILE  ->  systemctl restart clearflight
  Data directory: $DATA_DIR
  Pre-start hook: create /etc/clearflight/pre-start.sh (sourced by start.sh)

To expose it externally, configure a reverse proxy as shown in deploy/nginx.conf.example
(keep its access-log suppression, otherwise session tokens in SSE / download URLs leak into access_log).
EOF
    exit 0
  fi
  sleep 0.5
done

journalctl -u clearflight -n 50 --no-pager || true
die "Startup failed: see the logs above"
