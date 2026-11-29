"""Built-in credential type catalog (the equivalent of AWX built-in credential types).

This module holds data only and imports no clearflight submodule, so the repository layer can
use it without an import cycle:
- `CredentialTypeRepository` seeds these rows on first boot (INSERT ... ON CONFLICT DO NOTHING)
- `ensure_seeded()` upserts by name, so changing a built-in definition needs no schema change

Field semantics match AWX:
- inputs.fields[]: {id, type, label, secret, help_text, multiline, choices, default}
- inputs.required[]: ids of required fields
- injectors.env / injectors.extra_vars / injectors.file
  file keys look like "template.ext"; the rendered content template is written to a temp
  file, and the path is exposed both as the variable af.filename.<key> and the
  environment variable CLEARFLIGHT_CRED_FILE_<KEY>.
"""
from __future__ import annotations

from typing import Any, Dict, List

#: kind enum (kept in sync with the CHECK constraint on `credential_types.kind`)
KINDS = ("ssh", "vault", "cloud", "scm", "api", "custom")

MANAGED_IDS = {
    "vault": "af0000000002",
    "scm": "af0000000003",
    "cloud": "af0000000004",
    "api": "af0000000005",
    "basic": "af0000000006",
}


def _type(
    name: str,
    kind: str,
    display: str,
    description: str,
    fields: List[Dict[str, Any]],
    required: List[str],
    injectors: Dict[str, Any],
) -> Dict[str, Any]:
    return {
        "id": MANAGED_IDS[name],
        "name": name,
        "kind": kind,
        "display": display,
        "description": description,
        "inputs": {"fields": fields, "required": required},
        "injectors": injectors,
    }


SEED_TYPES: List[Dict[str, Any]] = [
    # ---------------------------------------------------------------- Vault
    _type(
        name="vault",
        kind="vault",
        display="Ansible Vault",
        description="Password that decrypts ansible-vault files.",
        fields=[
            {"id": "vault_id", "type": "string", "label": "Vault ID", "default": "",
             "help_text": "Set --vault-id when using multiple vaults; leave blank for the default."},
            {"id": "vault_password", "type": "string", "label": "Vault Password", "secret": True},
        ],
        required=["vault_password"],
        injectors={
            "env": {
                "CLEARFLIGHT_VAULT_ID": "{{ vault_id }}",
                "CLEARFLIGHT_VAULT_PASSWORD": "{{ vault_password }}",
            },
            "extra_vars": {
                "vault_id": "{{ vault_id }}",
                "vault_password": "{{ vault_password }}",
            },
        },
    ),
    # ---------------------------------------------------------------- SCM
    _type(
        name="scm",
        kind="scm",
        display="Source Repository",
        description="Account and private key for Git / SVN checkouts.",
        fields=[
            {"id": "username", "type": "string", "label": "Username"},
            {"id": "password", "type": "string", "label": "Password / Token", "secret": True},
            {"id": "ssh_key_data", "type": "string", "label": "SSH Private Key", "secret": True,
             "multiline": True,
             "help_text": "Never written to a temp file. If you need a file path, write it "
                          "yourself in the workflow via {{ cred.<name>.ssh_key_data }} "
                          "(umask 077) and clean it up."},
        ],
        required=["username"],
        injectors={
            "env": {
                "CLEARFLIGHT_SCM_USERNAME": "{{ username }}",
                "CLEARFLIGHT_SCM_PASSWORD": "{{ password }}",
            },
            "extra_vars": {
                "scm_username": "{{ username }}",
                "scm_password": "{{ password }}",
            },
            # No more file injection: credentials are only stored encrypted, and values
            # are used via env / extra_vars / {{ cred.* }}. Built-in types never write to
            # disk -- once a private key lands on disk there is one more path for it to be
            # cp'ed into the workspace and collected as an artifact, and value-based
            # redaction cannot cover that path.
        },
    ),
    # ---------------------------------------------------------------- Cloud
    _type(
        name="cloud",
        kind="cloud",
        display="Cloud Account",
        description="Generic cloud credentials (client id / secret / tenant).",
        fields=[
            {"id": "client_id", "type": "string", "label": "Client ID"},
            {"id": "client_secret", "type": "string", "label": "Client Secret", "secret": True},
            {"id": "tenant", "type": "string", "label": "Tenant / Project", "default": ""},
        ],
        required=["client_id", "client_secret"],
        injectors={
            "env": {
                "CLEARFLIGHT_CLOUD_CLIENT_ID": "{{ client_id }}",
                "CLEARFLIGHT_CLOUD_CLIENT_SECRET": "{{ client_secret }}",
                "CLEARFLIGHT_CLOUD_TENANT": "{{ tenant }}",
            },
            "extra_vars": {
                "cloud_client_id": "{{ client_id }}",
                "cloud_client_secret": "{{ client_secret }}",
                "cloud_tenant": "{{ tenant }}",
            },
        },
    ),
    # ---------------------------------------------------------------- Basic
    # kind reuses custom (the CHECK allows ssh/vault/cloud/scm/api/custom) -- managed=1 is what
    # makes a built-in type non-deletable and non-editable.
    _type(
        name="basic",
        kind="custom",
        display="Username & Password",
        description="Generic username + password credential. Reference the fields directly as "
                    "{{ cred.<name>.user }} / {{ cred.<name>.password }} -- one type can "
                    "carry any number of accounts.",
        fields=[
            {"id": "user", "type": "string", "label": "Username",
             "help_text": "Login username"},
            {"id": "password", "type": "string", "label": "Password", "secret": True,
             "help_text": "Login password"},
        ],
        required=["user", "password"],
        injectors={
            "env": {
                "CLEARFLIGHT_BASIC_USER": "{{ user }}",
                "CLEARFLIGHT_BASIC_PASSWORD": "{{ password }}",
            },
        },
    ),
    # ---------------------------------------------------------------- API
    _type(
        name="api",
        kind="api",
        display="HTTP API",
        description="Credential for calling an external HTTP API: URL + token, injected as "
                    "api_url / api_token.",
        fields=[
            {"id": "api_url", "type": "string", "label": "API URL",
             "help_text": "For example https://api.example.com"},
            {"id": "api_token", "type": "string", "label": "Token", "secret": True,
             "help_text": "Bearer token / API key"},
            {"id": "header_name", "type": "string", "label": "Header Name", "default": "Authorization",
             "choices": ["Authorization", "X-API-Key", "X-Auth-Token"]},
        ],
        required=["api_url", "api_token"],
        injectors={
            "env": {
                "CLEARFLIGHT_API_URL": "{{ api_url }}",
                "CLEARFLIGHT_API_TOKEN": "{{ api_token }}",
                "CLEARFLIGHT_API_HEADER": "{{ header_name }}",
            },
            "extra_vars": {
                "api_url": "{{ api_url }}",
                "api_token": "{{ api_token }}",
                "api_header_name": "{{ header_name }}",
            },
        },
    ),
]


def by_name(name: str) -> Dict[str, Any]:
    for t in SEED_TYPES:
        if t["name"] == name:
            return t
    raise KeyError(name)
