"""Component request/response models.

A component is a database row (`components` + `component_pipelines`). Since 3.1.0 there is no
yml mirror beside it, so responses carry no `path` / `file_state`: the row is the component.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator


class PipelineOut(BaseModel):
    """A workflow bound to a component (the same workflow may be bound per environment)."""

    model_config = ConfigDict(extra="allow")

    id: str = ""
    name: str = ""
    path: str = ""
    env: str = "default"
    display: str = ""
    params: Dict[str, Any] = Field(default_factory=dict)
    # Preselected when starting a release (at most one per component)
    default: bool = False


class PipelineIn(BaseModel):
    """Input for one binding (extra=forbid: a mistyped field must fail loudly, not be
    silently dropped)."""

    model_config = ConfigDict(extra="forbid")

    id: str = ""
    name: str = ""
    path: str = ""
    env: str = "default"
    display: str = ""
    params: Dict[str, Any] = Field(default_factory=dict)
    default: bool = False

    @model_validator(mode="after")
    def _exactly_one_ref(self) -> "PipelineIn":
        """Reject name+path here, so the answer is a 422 about the request body.

        The service does enforce the same rule (it builds a `PipelineRef`), but it runs after
        routing: the caller got a 400 "Invalid pipeline definition" instead of a validation
        error naming the field, and the two layers disagreed about which key wins (2.9.3 🟡8).
        """
        has_name = bool(self.name.strip())
        has_path = bool(self.path.strip())
        if has_name and has_path:
            raise ValueError("Provide exactly one of name or path, not both")
        if not has_name and not has_path:
            raise ValueError("Provide either name or path")
        return self


class ComponentCreateIn(BaseModel):
    """Create a component.

    Deliberately **excluded**: tags / branch / default_version.
    - branch and tags are not fetched here: repository access is often not configured at
      creation time, and blocking on a `git ls-remote` (8 seconds worst case) for two
      display fields is not worth it; they are queried live when the component is opened
    - tags are human-facing classification labels with no git equivalent; better to omit
      them than to have users fill in filler text
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=64,
                      description="Component name (lowercase letters / digits / . / - / _)")
    display: str = Field("", max_length=120,
                         description="Display name (optional, defaults to name)")
    description: str = Field("", max_length=500)
    repo: str = Field("", max_length=2048,
                      description="Code repository URL (optional, used to probe branches "
                                  "and versions)")
    owner: str = Field("", max_length=64, description="Owner / team (optional)")
    build_file: str = Field("", max_length=200,
                            description="Build file path relative to the repository root "
                                        "(pom.xml, package.json, build.gradle, Cargo.toml, "
                                        "pyproject.toml, Chart.yaml, *.csproj, Dockerfile, "
                                        "version.txt); read to suggest the version")
    template: str = Field("", max_length=64,
                          description="Component template name or id (optional); empty means "
                                      "no template")
    custom: Dict[str, Any] = Field(default_factory=dict,
                                   description="Values for the template's fields; validated "
                                               "against the template")
    pipelines: List[PipelineIn] = Field(default_factory=list,
                                        description="At least one binding (name or path "
                                                    "pointing to an existing workflow)")


class ComponentUpdateIn(BaseModel):
    """Update component metadata.

    `None` = leave the field untouched, empty string = clear it. `name` is not updatable:
    it is the file name and the reference key in the release ledger, so renaming means a
    different component.
    """

    model_config = ConfigDict(extra="forbid")

    display: Optional[str] = Field(None, max_length=120)
    description: Optional[str] = Field(None, max_length=500)
    repo: Optional[str] = Field(None, max_length=2048)
    owner: Optional[str] = Field(None, max_length=64)
    default_version: Optional[str] = Field(None, max_length=64)
    build_file: Optional[str] = Field(None, max_length=200)
    # Omitted = leave the template alone; "" = detach it (values stay on the row)
    template: Optional[str] = Field(None, max_length=64)
    custom: Optional[Dict[str, Any]] = Field(None, description="Whole value object to replace")
    expected_mtime_ns: Optional[str] = None


class DefaultPipelineIn(BaseModel):
    """Mark one binding as the default. `id` is most precise; env (label) / pipeline
    (workflow name) also work."""

    model_config = ConfigDict(extra="forbid")

    id: str = ""
    pipeline: str = ""
    env: str = ""
    expected_mtime_ns: Optional[str] = None


class ComponentPipelinesIn(BaseModel):
    """Replace the component's binding list wholesale.

    expected_mtime_ns is an optimistic lock: pass the mtime read last time, and a 409 is
    returned if someone else has changed the file.
    """

    model_config = ConfigDict(extra="forbid")

    pipelines: List[PipelineIn]
    # Nanosecond integers exceed the JS safe integer range, so they are passed as strings
    # to avoid truncation in JSON
    expected_mtime_ns: Optional[str] = None


class ComponentPipelinesOut(BaseModel):
    """Write result: component name, new revision token and binding list."""

    name: str
    mtime_ns: str = "0"
    pipelines: List[PipelineOut] = Field(default_factory=list)
    # Only for set-default-pipeline: false means it already was the default, nothing written
    changed: bool = True


class ComponentTagsIn(BaseModel):
    """Bulk label edit for the component list view.

    `names` is a selection (the list view can select across a filtered page), so it is a list of
    component names rather than a "filter expression": the caller already knows exactly what it
    checked. `add` and `remove` are applied in one pass; removing wins over adding the same label.
    """

    model_config = ConfigDict(extra="forbid")

    names: List[str] = Field(..., min_length=1, max_length=200,
                             description="Component names to label")
    add: List[str] = Field(default_factory=list, description="Labels to add")
    remove: List[str] = Field(default_factory=list, description="Labels to remove")

    @model_validator(mode="after")
    def _something_to_do(self) -> "ComponentTagsIn":
        if not self.add and not self.remove:
            raise ValueError("Provide at least one label in add or remove")
        return self


class ComponentTagsOut(BaseModel):
    """What a bulk label edit actually changed.

    `skipped` is not an error: the request was valid, but that component would exceed the label
    limit or was being edited elsewhere at the same time.
    """

    updated: int = 0
    unchanged: int = 0
    names: List[str] = Field(default_factory=list)
    missing: List[str] = Field(default_factory=list)
    skipped: List[Dict[str, str]] = Field(default_factory=list)
    tags: List[str] = Field(default_factory=list)
    removed: List[str] = Field(default_factory=list)


class ComponentTemplateRefOut(BaseModel):
    """Which template a component follows (the field definitions are fetched once per page)."""

    id: str
    name: str
    display: str = ""


class ComponentCustomIssueOut(BaseModel):
    """A required field still left empty. Informational: it never blocks a release."""

    key: str
    label: str = ""
    reason: str = "required"


class ComponentOut(BaseModel):
    """Component card: metadata + latest release + version suggestion.

    extra=allow passes through fields added to the yml in the future, so the frontend need
    not wait for the backend model to change.
    """

    model_config = ConfigDict(extra="allow")

    name: str
    display: str = ""
    description: str = ""
    repo: str = ""
    branch: str = ""
    owner: str = ""
    tags: List[str] = Field(default_factory=list)
    default_version: str = "0.1.0"
    build_file: str = ""
    # Revision token (nanoseconds since the epoch, as a string), echoed back as an optimistic
    # lock when changing bindings. The name is historical: it used to be the yml's mtime.
    mtime_ns: str = "0"
    template: Optional[ComponentTemplateRefOut] = None
    custom: Dict[str, Any] = Field(default_factory=dict)
    custom_issues: List[ComponentCustomIssueOut] = Field(default_factory=list)
    pipelines: List[PipelineOut] = Field(default_factory=list)
    last_release: Optional[Dict[str, Any]] = None
    last_version: str = ""
    next_version: str = ""


class ComponentRefsOut(BaseModel):
    """Live repository info for a component (queried on open, not in lists).

    `error` values: `no_repo` no repository configured, `bad_repo` invalid URL,
    `unreachable` cannot connect (private repo without credentials / offline / timeout).
    """

    component: str
    repo: str = ""
    ok: bool = False
    branch: str = ""
    branches: List[str] = Field(default_factory=list)
    tags: List[str] = Field(default_factory=list)
    version: str = ""
    error: str = ""
    detail: str = ""


class ComponentFileVersionOut(BaseModel):
    """Version read from the component's build file on a chosen branch.

    `error` values mirror `ComponentRefsOut` plus `no_file` (no build file configured),
    `no_branch`, `bad_path`, `not_found` (file missing on that branch), `no_version`
    (file parsed but no version found) and `too_large`.
    """

    component: str
    repo: str = ""
    ok: bool = False
    file: str = ""
    branch: str = ""
    version: str = ""
    error: str = ""
    detail: str = ""


class NextVersionOut(BaseModel):
    """Version suggestion used by the create-release dialog."""

    component: str
    env: str = "default"
    current: str = ""
    next: str = ""
    default_version: str = "0.1.0"
    pipelines: List[PipelineOut] = Field(default_factory=list)


class ComponentDeleteOut(BaseModel):
    """Result of deleting a component: whether history forced the call."""

    name: str
    deleted: bool = True
    releases: int = 0
    forced: bool = False
