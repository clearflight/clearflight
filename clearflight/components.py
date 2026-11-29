"""Component registry: data model, validation and the yml export format.

A component = "what can be released" plus "which pipeline releases it". It is a database row
(`components` + `component_pipelines`); this module defines the shape, validates a definition, and
renders one back to yml for export. The text below is what `GET /components/{name}/yaml` returns:

    name: sample-app
    display: Sample App
    description: Build → Test → Package → Deploy
    repo: https://example.com/git/sample-app.git
    default_version: "1.0.0"
    pipelines:
      - name: sample-app-ci      # workflow name (or use path to point at a file directly)
        env: prod
        display: Production Release
        params: { deploy_target: prod }

`discover_components*` walks a directory and is used by the CLI and tests; nothing scans a
directory at request time. Components are created through the API or the UI and live in the
database, so a fresh installation starts with an empty registry.
"""
from __future__ import annotations

import io
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


class ComponentError(Exception):
    pass


class PipelineRef(BaseModel):
    """One release pipeline bound to a component."""

    model_config = ConfigDict(extra="forbid")

    # Stable identity of the binding. Unique within a component; older yml files without it get
    # p1/p2... assigned by position at load time.
    # With it, "two bindings" no longer need env to tell them apart — env may repeat or be empty.
    id: str = Field("", description="Binding id (unique per component, by position if omitted)")
    name: str = Field("", description="workflow name")
    path: str = Field("", description="workflow file path (mutually exclusive with name)")
    # A pure label: it takes part in no validation and does not decide where to release.
    # It exists only so humans can tell entries apart when reading the yml.
    env: str = Field("default", description="Binding label (may repeat or be empty; only a label)")
    display: Optional[str] = None
    params: Dict[str, Any] = Field(default_factory=dict)
    # Default binding: preselected when starting a release. At most one per component.
    # Not mandatory — without a flag the first entry in the list is used, so old components need
    # no yml change.
    default: bool = Field(False, description="Whether this is the default pipeline (at most one)")

    @field_validator("env")
    @classmethod
    def _env(cls, v: str) -> str:
        v = (v or "").strip() or "default"
        if len(v) > 32:
            raise ValueError("env must be at most 32 characters")
        return v

    @field_validator("id")
    @classmethod
    def _id(cls, v: str) -> str:
        v = (v or "").strip()
        if len(v) > 32:
            raise ValueError("pipeline id must be at most 32 characters")
        return v

    @model_validator(mode="after")
    def _check(self) -> "PipelineRef":
        """Exactly one of name / path.

        "At least one" used to be enough, and the two layers then disagreed about which one
        wins: validation looked up `name or path` while execution preferred `workflow_path`.
        `PipelineRef(name="workflow-A", path="/tmp/workflow-B.yml")` was therefore accepted,
        validated against A, and ran B (2.9.3 review 🟡8).
        """
        has_name = bool((self.name or "").strip())
        has_path = bool((self.path or "").strip())
        if has_name and has_path:
            raise ValueError("A pipeline must provide exactly one of name or path, not both")
        if not has_name and not has_path:
            raise ValueError("A pipeline must provide either name or path")
        return self

    @property
    def key(self) -> str:
        """The one thing this ref points at. Use this instead of `name or path`."""
        return (self.name or "").strip() or (self.path or "").strip()


class Component(BaseModel):
    """A releasable component."""

    model_config = ConfigDict(extra="forbid")

    name: str
    display: Optional[str] = None
    description: Optional[str] = None
    repo: Optional[str] = None
    # Repository default branch: probed from git when the component is created and recorded as
    # metadata only (components are not released per branch)
    branch: Optional[str] = None
    owner: Optional[str] = None
    tags: List[str] = Field(default_factory=list)
    default_version: str = "0.1.0"
    pipelines: List[PipelineRef] = Field(default_factory=list)
    path: Optional[str] = None  # not a YAML field, backfilled after loading

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        v = (v or "").strip()
        if not NAME_RE.match(v):
            raise ValueError(
                "component.name may only contain lowercase letters/digits/./-/_ and must start "
                "with a letter or digit (max 64)")
        return v

    @field_validator("default_version")
    @classmethod
    def _default_version(cls, v: str) -> str:
        v = (v or "").strip()
        if not v:
            raise ValueError("default_version cannot be empty")
        if len(v) > 64 or any(c.isspace() for c in v):
            raise ValueError(
                "default_version must be at most 64 characters and contain no whitespace")
        return v

    @model_validator(mode="after")
    def _check(self) -> "Component":
        if not self.pipelines:
            raise ValueError("A component must bind at least one pipeline")

        # Identity is id, not env. Older yml files have no id: assign p1/p2... by position
        # (stable without being written back — the list order does not change, so every load
        # yields the same ids; once a binding is edited online the id is written into the yml and
        # fixed, so later reordering cannot shift it.)
        used = set()
        for i, p in enumerate(self.pipelines):
            if not p.id:
                n = i + 1
                while f"p{n}" in used:
                    n += 1
                p.id = f"p{n}"
            if p.id in used:
                raise ValueError(f"Pipeline id must be unique within a component: {p.id}")
            used.add(p.id)

        # env no longer has a uniqueness constraint — it is just a human-readable label.
        # "Default" is still at most one: with two entries marked default, the release dialog has
        # no answer for which to preselect.
        defaults = [p for p in self.pipelines if p.default]
        if len(defaults) > 1:
            raise ValueError(
                "At most one pipeline per component may be marked default: true ("
                + ", ".join(p.id for p in defaults) + ")")
        return self


# ---------------------------------------------------------------- loading and discovery


def load_component_dict(raw: Any, source_path: Optional[str] = None) -> Component:
    try:
        comp = Component(**(raw or {}))
    except Exception as exc:
        raise ComponentError(f"Invalid component definition: {exc}") from exc
    comp.path = source_path or comp.path
    return comp


def load_component_file(path: str | Path) -> Component:
    p = Path(path).expanduser().resolve()
    if not p.exists():
        raise ComponentError(f"Component file not found: {p}")
    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ComponentError(f"YAML parse failed: {exc}") from exc
    if not isinstance(raw, dict):
        raise ComponentError(f"Component file must be a YAML mapping: {p}")
    return load_component_dict(raw, source_path=str(p))


def discover_components_with_errors(
        dirs: List[Path]) -> "tuple[List[Component], List[Dict[str, str]]]":
    """Scan component YAMLs in the directories and also **return the files that failed to parse**.

    The synchronous `discover_components` silently skips broken files — one malformed field makes
    the component disappear from the list with nothing visible in the UI (Phase-4 review issue 4).
    Here the failure list is returned too, so the UI can show "N component files could not be
    parsed".
    """
    out: List[Component] = []
    broken: List[Dict[str, str]] = []
    index: Dict[str, int] = {}
    seen_files: set = set()
    for d in dirs:
        if not d.exists():
            continue
        for p in sorted(d.rglob("*")):
            if p.suffix.lower() not in (".yml", ".yaml"):
                continue
            rp = str(p.resolve())
            if rp in seen_files:
                continue
            seen_files.add(rp)
            try:
                comp = load_component_file(p)
            except ComponentError as exc:
                broken.append({"file": str(p), "name": p.stem, "error": str(exc)})
                continue
            if comp.name in index:
                out[index[comp.name]] = comp
            else:
                index[comp.name] = len(out)
                out.append(comp)
    return out, broken


def discover_components(dirs: List[Path]) -> List[Component]:
    """Scan component YAMLs in the directories; files that fail to parse are silently skipped
    (without blocking the whole list).

    Same-named components: the later one wins (directory order is priority).
    Use `discover_components_with_errors` when you need to know "which files are broken".
    """
    return discover_components_with_errors(dirs)[0]


def normalize_pipelines(items: Any) -> List[Dict[str, Any]]:
    """Normalize pipelines into a pure dict list that can be compared verbatim (empty env ->
    default, empty id -> pN)."""
    out: List[Dict[str, Any]] = []
    for i, p in enumerate(items or []):
        if isinstance(p, PipelineRef):
            p = p.model_dump()
        if not isinstance(p, dict):
            continue
        params = p.get("params") or {}
        out.append({
            "id": str(p.get("id") or "").strip() or f"p{i + 1}",
            "name": str(p.get("name") or "").strip(),
            "path": str(p.get("path") or "").strip(),
            "env": str(p.get("env") or "").strip() or "default",
            "display": str(p.get("display") or "").strip(),
            "params": dict(params) if isinstance(params, dict) else {},
            "default": bool(p.get("default")),
        })
    return out


_NEW_HEADER = """\
# Exported by ClearFlight. Edit the component in the UI (or through the API), not this
# file: an export is never read back into the registry.
"""


def render_component_yaml(
    *,
    name: str,
    display: str = "",
    description: str = "",
    repo: str = "",
    branch: str = "",
    owner: str = "",
    tags: Optional[List[str]] = None,
    default_version: str = "0.1.0",
    build_file: str = "",
    template: str = "",
    custom: Optional[Dict[str, Any]] = None,
    pipelines: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """Render a component row as yml text (the export format).

    Field order is fixed (name -> metadata -> template values -> pipelines) and empty values
    are omitted, so the text reads like something a person wrote rather than a string of empty
    keys. `template` is the template's *name*, not its id: the export is meant to be read, and
    a name can be resolved by a person without a lookup.
    """
    data: Dict[str, Any] = {"name": name}
    for key, value in (("display", display), ("description", description),
                       ("repo", repo), ("branch", branch), ("owner", owner)):
        if (value or "").strip():
            data[key] = value.strip()
    if tags:
        data["tags"] = [str(t) for t in tags if str(t).strip()]
    data["default_version"] = (default_version or "0.1.0").strip()
    if (build_file or "").strip():
        data["build_file"] = build_file.strip()
    if (template or "").strip():
        data["template"] = template.strip()
    if custom:
        data["custom"] = dict(custom)
    data["pipelines"] = list(pipelines or [])

    # Dump with ruamel: PyYAML does not indent block sequences (`- id` starts at column 0), which
    # looks far from hand-written yml; ruamel allows sequence=4/offset=2.
    from ruamel.yaml import YAML

    ry = YAML()
    ry.indent(mapping=2, sequence=4, offset=2)
    ry.allow_unicode = True
    from ruamel.yaml.comments import CommentedMap, CommentedSeq

    def conv(v: Any) -> Any:
        if isinstance(v, dict):
            m = CommentedMap()
            for k, val in v.items():
                m[k] = conv(val)
            return m
        if isinstance(v, (list, tuple)):
            q = CommentedSeq()
            for item in v:
                q.append(conv(item))
            return q
        return v

    buf = io.StringIO()
    ry.dump(conv(data), buf)
    return _NEW_HEADER + buf.getvalue()
