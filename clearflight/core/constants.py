"""Names the run reserves for itself.

One list, three readers: the schema (rejects a step that shadows an input), the context
repository (splits `ctx.run` from `ctx.vars`), and the engine (rebuilds the variable table on
rerun). Keeping it here instead of in the repository layer avoids an import cycle from
`schema` back into `repositories`.
"""

from __future__ import annotations

import re

#: Application role name shape: a lowercase first letter, then lowercase letters / digits /
#: underscore / hyphen. Kept here so the schema can validate `roles: [qa]` with the exact same
#: rule the role service uses when a custom role is created — otherwise `roles: [QA]` would be
#: accepted silently and turn into a gate only an administrator can ever pass.
ROLE_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")

#: Run metadata injected by the engine. Always written, empty string when unavailable, so a
#: template referencing one of them never changes behaviour because a key is missing.
BUILTIN_KEYS = frozenset({
    "run_id", "workflow", "workspace", "artifacts_dir",
    "clearflight_home", "clearflight_examples", "now",
    "component", "application_id",
    # Initiator: user=display name / user_id=user id / user_source=identity source
    "user", "user_id", "user_source",
})
