"""Create components for browser tests through the API.

The registry has no file entry point since 3.1.0, so a browser fixture can no longer drop a yml
into a directory and expect it to appear. It starts the server, then creates the components over
HTTP -- which is also the path the product documents.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request


def create(base: str, name: str, *, display: str = "", owner: str = "",
           workflows=(), tags=()) -> dict:
    """Create one component bound to every workflow in `workflows`, then add `tags`."""
    body = {
        "name": name,
        "display": display or name,
        "owner": owner,
        "pipelines": [{"name": wf} for wf in workflows],
    }
    out = _post(base, "/api/v1/components", body)
    if tags:
        _post(base, "/api/v1/components/tags", {"names": [name], "add": list(tags)})
    return out


def _post(base: str, path: str, body: dict) -> dict:
    req = urllib.request.Request(
        base + path, data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        raise AssertionError(f"{path} -> {e.code}: {e.read().decode()[:300]}") from None
