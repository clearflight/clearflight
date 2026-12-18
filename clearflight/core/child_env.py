"""The host environment a step's child process is allowed to inherit.

One policy, two backends that reach it differently. `backend_local` builds the child
environment from scratch, so it can simply not copy anything. `ansible-runner` seeds its
child from `os.environ.copy()` and only then merges `envvars`, so the ansible backend has to
*replace* `config.env` before the run starts -- leaving it alone hands the service's own
variables to every `shell` step.

That is not theoretical. The service is normally started with `CLEARFLIGHT_DB_URL` in its
environment, and that DSN carries the database password. A step that reads its own
environment -- `env > env.txt`, a custom module, a playbook task -- could turn it into an
artifact, without declaring a credential and without being an administrator (DEF-011).
`CLEARFLIGHT_SECRET_KEY` and `CLEARFLIGHT_AUTH_TOKEN` ride the same path.

The rule: inherit an allow-list of things a command needs to run, plus whatever the operator
named in `CLEARFLIGHT_ENV_PASSTHROUGH`. The `CLEARFLIGHT_` prefix is reserved and cannot be
opened that way -- it is the service's configuration, not a step's input.
"""

from __future__ import annotations

import os
from typing import Dict, Iterable

#: Host variables a step inherits. Keep this to what a command needs to execute: the service
#: environment usually also holds the credential master key, the operator token and cloud
#: provider keys, and `env | sort > env.txt` + `artifacts: [env.txt]` turns a step into a
#: readable copy of all of it for anyone who can write a step.
PASSTHROUGH_ENV = (
    "PATH", "HOME", "TMPDIR", "TMP", "TEMP", "SHELL", "USER", "LOGNAME",
    "LANG", "LANGUAGE", "TZ",
    "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "LC_NUMERIC", "LC_TIME", "LC_COLLATE",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
    "http_proxy", "https_proxy", "no_proxy", "all_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
)

#: Platform-reserved namespace: never inherited, even when named in `env_passthrough`.
RESERVED_PREFIX = "CLEARFLIGHT_"

#: Runner-injected keys a step must keep for the ansible callback to work (DEF-012).
#:
#: `prepare()` puts these in `config.env` and nowhere in `os.environ`:
#:   - the callback plugin path / load flag / stdout callback produce the `runner_on_*` events
#:     that carry the module result;
#:   - `AWX_ISOLATED_DATA_DIR` is where the display callback writes those events. Without it
#:     the callback raises, the step yields no result and the engine re-runs it on the local
#:     backend (DEF-012).
#:
#: An exact set, not the `ANSIBLE_` / `AWX_` prefixes (DEF-013): the prefix also admits
#: `ANSIBLE_VAULT_PASSWORD_FILE`, `ANSIBLE_SSH_ARGS` (which may carry a password),
#: `ANSIBLE_PRIVATE_KEY_FILE`, and ten executor-only settings a business step has no use for.
#: A new callback requirement must be added here explicitly.
KEEP_KEYS = (
    "ANSIBLE_CALLBACK_PLUGINS",
    "ANSIBLE_LOAD_CALLBACK_PLUGINS",
    "ANSIBLE_STDOUT_CALLBACK",
    "AWX_ISOLATED_DATA_DIR",
)


def inherited_environment(passthrough: Iterable[str] = ()) -> Dict[str, str]:
    """The host portion of a step's environment: allow-list + explicit opt-in, never reserved.

    `passthrough` is `execution.env_passthrough` (`CLEARFLIGHT_ENV_PASSTHROUGH`). Naming a
    `CLEARFLIGHT_*` variable there does not grant access to it.
    """
    env: Dict[str, str] = {}
    for name in (*PASSTHROUGH_ENV, *passthrough):
        name = str(name or "").strip()
        if not name or name.startswith(RESERVED_PREFIX):
            continue
        if name in os.environ:
            env[name] = os.environ[name]
    for name in KEEP_KEYS:
        if name in os.environ:
            env.setdefault(name, os.environ[name])
    return env


#: Reserved-namespace keys a step may legitimately receive. Everything else under
#: `CLEARFLIGHT_` is refused at the exit of both backends (P4, formerly a blacklist).
#:
#: The *inherited* half is already closed by `RESERVED_PREFIX`; this set governs the *injected*
#: half -- `ctx.env` / `envvars`, merged in afterwards. A blacklist of known service settings
#: silently goes stale: add `CLEARFLIGHT_REDIS_URL` to config.py and it flows into every step
#: until somebody remembers to extend the tuple. A whitelist fails closed by default.
#:
#: What is here is deliberately not "everything the application uses": it is what the engine,
#: the credential injectors and the script-context bundle actually pass to a child. Note
#: `CLEARFLIGHT_VAULT_PASSWORD` / `SCM_PASSWORD` etc. are *credential injector* keys, not
#: service configuration -- blocking them would break those credential types.
ALLOWED_INJECTION = frozenset({
    # engine / runtime
    "CLEARFLIGHT_RUN_ID", "CLEARFLIGHT_WORKSPACE",
    "CLEARFLIGHT_PY_SCRIPT_ALLOWED_HOSTS", "CLEARFLIGHT_PY_SCRIPT_REPO",
    "CLEARFLIGHT_RESULT_FILE", "CLEARFLIGHT_RESULT_FD",
    "CLEARFLIGHT_CREDENTIALS_FILE", "CLEARFLIGHT_CREDENTIALS_FD",
    "CLEARFLIGHT_CONTEXT_FILE", "CLEARFLIGHT_CONTEXT_DIR",
    "CLEARFLIGHT_ARTIFACT_CHANNEL", "CLEARFLIGHT_ARTIFACT_TOKEN",
    "CLEARFLIGHT_GUARD_POLICY", "CLEARFLIGHT_PROTECT_PATHS",
    # credential injectors (see credential_catalog.py)
    "CLEARFLIGHT_API_URL", "CLEARFLIGHT_API_TOKEN", "CLEARFLIGHT_API_HEADER",
    "CLEARFLIGHT_BASIC_USER", "CLEARFLIGHT_BASIC_PASSWORD",
    "CLEARFLIGHT_CLOUD_CLIENT_ID", "CLEARFLIGHT_CLOUD_CLIENT_SECRET",
    "CLEARFLIGHT_CLOUD_TENANT",
    "CLEARFLIGHT_SCM_USERNAME", "CLEARFLIGHT_SCM_PASSWORD",
    "CLEARFLIGHT_VAULT_ID", "CLEARFLIGHT_VAULT_PASSWORD",
})

#: Per-run placeholders for credential plaintext; numbered / named at runtime.
ALLOWED_INJECTION_PREFIXES = ("CLEARFLIGHT_CRED_REF_", "CLEARFLIGHT_CRED_FILE_")


def guard_injection(env: Dict[str, str], where: str) -> Dict[str, str]:
    """Refuse to run a step carrying any reserved-namespace key we did not expect.

    Raising, not stripping: a step that silently loses `CLEARFLIGHT_DB_URL` looks identical to
    one that never had it, and the caller has no way to tell that the engine leaked. The
    environment is built by us -- an unknown `CLEARFLIGHT_*` name means either a new service
    setting that must be classified here, or a bug. A failed step is the honest outcome.
    """
    hits = sorted(
        name for name in env
        if name.startswith(RESERVED_PREFIX)
        and name not in ALLOWED_INJECTION
        and not name.startswith(ALLOWED_INJECTION_PREFIXES)
    )
    if hits:
        raise RuntimeError(
            f"{where}: refusing to hand an unclassified reserved variable to a step "
            f"({', '.join(hits)}); add it to ALLOWED_INJECTION only if a step is meant to see it")
    return env
