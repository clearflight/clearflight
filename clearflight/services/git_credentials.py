"""SCM credential injection for git subprocesses.

Workflow sync and the component refs / build-file reader both shell out to ``git``. Neither
may rely on a system-level git credential (a shared ``~/.git-credentials`` or credential helper
would let one application's token answer for another), so the application's **SCM credential**
is resolved here and handed to the child process only:

- http(s): a 0600 ``GIT_ASKPASS`` script reads the username / password from environment
  variables, with ``GIT_TERMINAL_PROMPT=0`` (with credentials configured, stop hanging on the
  interactive prompt);
- ssh: ``GIT_SSH_COMMAND`` points at the private key, ``IdentitiesOnly=yes`` (keep ssh-agent
  out of it).

Plaintext lives only in the child environment and a 0600 temp file for the duration of the
context manager; it never touches the database, and ``CredentialService`` registers it for log
redaction the moment it is resolved.
"""
from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Dict, Tuple

from ..repositories import Repositories
from .errors import BadRequest


class GitCredentialEnv:
    """Context manager injecting an application SCM credential into a git subprocess env.

    ``__enter__`` returns ``(env, credential_configured)``. With no credential name the current
    environment is passed through unchanged and ``credential_configured`` is ``False`` (a bare
    clone of a public repository).
    """

    def __init__(self, repos: Repositories, credential_name: str = "",
                 application_id: str = ""):
        self.repos = repos
        self.credential_name = (credential_name or "").strip()
        self.application_id = application_id or "default"
        self._tmpdir = ""

    def __enter__(self) -> Tuple[Dict[str, str], bool]:
        env = dict(os.environ)
        if not self.credential_name:
            return env, False

        from .credentials import CredentialService

        resolved = CredentialService(self.repos).resolve(
            [self.credential_name], application_id=self.application_id, register=False)
        values = (resolved.cred.get(self.credential_name) or {})
        if not values:
            raise BadRequest(f"Credential {self.credential_name} resolved to nothing")

        env["GIT_TERMINAL_PROMPT"] = "0"
        username = str(values.get("username") or "")
        password = str(values.get("password") or "")
        key_data = str(values.get("ssh_key_data") or "")

        if username or password:
            self._tmpdir = tempfile.mkdtemp(prefix="clearflight-git-")
            askpass = Path(self._tmpdir) / "askpass.sh"
            askpass.write_text(
                '#!/bin/sh\n'
                'case "$1" in\n'
                '  *Username*) printf "%s" "$CLEARFLIGHT_GIT_USERNAME" ;;\n'
                '  *Password*) printf "%s" "$CLEARFLIGHT_GIT_PASSWORD" ;;\n'
                '  *) printf "" ;;\n'
                'esac\n', encoding="utf-8")
            os.chmod(askpass, 0o700)
            env["GIT_ASKPASS"] = str(askpass)
            env["CLEARFLIGHT_GIT_USERNAME"] = username
            env["CLEARFLIGHT_GIT_PASSWORD"] = password

        if key_data:
            if not self._tmpdir:
                self._tmpdir = tempfile.mkdtemp(prefix="clearflight-git-")
            key_path = Path(self._tmpdir) / "id_key"
            if not key_data.endswith("\n"):
                key_data += "\n"        # a PEM key without a trailing newline fails to parse
            key_path.write_text(key_data, encoding="utf-8")
            os.chmod(key_path, 0o600)
            env["GIT_SSH_COMMAND"] = (
                f"ssh -i {key_path} -o IdentitiesOnly=yes"
                " -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null")
        return env, True

    def __exit__(self, *exc: Any) -> None:
        if self._tmpdir:
            shutil.rmtree(self._tmpdir, ignore_errors=True)
            self._tmpdir = ""


def hide_command(cmd: list) -> list:
    """Mask a URL (which may carry a token) before it reaches an error message."""
    out = []
    for i, part in enumerate(cmd):
        if i > 0 and cmd[i - 1] in ("clone", "fetch") and "://" in part:
            head, _, _rest = part.partition("://")
            out.append(f"{head}://***")
        else:
            out.append(part)
    return out
