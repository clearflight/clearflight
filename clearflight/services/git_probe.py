"""Probe metadata from a git repository: default branch and tag list.

There is only one use: **when the user opens a component**, tell them live which tags the
repository has and which branch is the default, so they do not have to open a browser and dig
through GitLab just for a version number.

    branch  the branch HEAD points at (main / master / develop ...)
    tags    all tags, semantic versions first and descending; non-semver ones appended as-is
    version the highest semantic tag (v1.2.3 -> 1.2.3)

Why `git ls-remote` instead of clone: we only need refs, a few KB of handshake is enough, and
nothing touches disk. Without a cache, opening and closing the dialog repeatedly would hit the
remote every time; caching for too long would lose the meaning of "live". The compromise -- a
60 second in-process TTL, which the frontend can bypass explicitly with `refresh=1`.

Private repositories without credentials, unreachable addresses, network timeouts -- all
**degrade to empty** (`ok=False`), and the caller shows "cannot read" based on that. Never
make it a blocking item.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from typing import Any, Dict, List, Optional, Tuple

from ..core.logging import get_logger

_log = get_logger("clearflight.git_probe")

DEFAULT_TIMEOUT = 8.0
#: `read_file_version` runs a shallow clone (unlike probe's `ls-remote`): a real repository,
#: especially over a corporate remote, easily needs more than the 8 seconds that suffice for
#: listing refs. Timing out there made the version box silently stay at the next-patch guess.
READ_FILE_TIMEOUT = 30.0
CACHE_TTL = 60.0
MAX_TAGS = 50
MAX_BRANCHES = 100
MAX_BUILD_FILE_BYTES = 64 * 1024

# v1.2.3 / 1.2.3 / 1.2.3-rc1 (pre-release suffixes are accepted too; sorting compares the
# base version)
_SEMVER = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?$")

# repo -> (monotonic time the result was obtained, result). Only successful results are
# cached: a failed probe leaves no cache entry, otherwise the user who just fixed repository
# permissions would still have to wait 60 seconds.
_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}


def clear_cache() -> None:
    """Clear the probe cache (used by tests, and gives ops a manual refresh path)."""
    _CACHE.clear()


def _base_env(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """The child env for a git call. Injected SCM credentials (GIT_ASKPASS / GIT_SSH_COMMAND)
    win; without them, git must never hang on an interactive prompt inside the server process."""
    env = dict(os.environ)
    if extra:
        env.update(extra)
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    env.setdefault("GIT_ASKPASS", "echo")
    return env


def _run_git(args: List[str], timeout: float,
             extra_env: Optional[Dict[str, str]] = None) -> Tuple[str, str, int]:
    """Return `(stdout, stderr, returncode)`; never raises."""
    try:
        proc = subprocess.run(
            ["git", *args],
            capture_output=True, text=True, timeout=timeout, env=_base_env(extra_env),
            stdin=subprocess.DEVNULL, check=False,
        )
    except subprocess.TimeoutExpired:
        _log.debug("git %s timed out after %ss", " ".join(args[:2]), timeout)
        return "", "timeout", -1
    except (FileNotFoundError, OSError) as exc:
        _log.debug("git %s failed: %r", " ".join(args[:2]), exc)
        return "", str(exc), -1
    if proc.returncode != 0:
        _log.debug("git %s exited with code %s: %s", " ".join(args[:2]), proc.returncode,
                   (proc.stderr or "").strip()[:200])
    return proc.stdout, proc.stderr or "", proc.returncode


#: stderr markers that mean "the remote refused us" rather than "it is unreachable".
_AUTH_HINTS = (
    "authentication failed",
    "invalid username or password",
    "could not read username",
    "could not read password",
    "http basic: access denied",
    "permission denied (publickey)",
    "host key verification failed",
    "repository not found",
    "remote: not found",
    "access denied",
    "terminal prompts disabled",
)


def _classify_git_error(stderr: str, credential_configured: bool) -> str:
    """Map a failed git stderr to a stable error code; never echo the stderr itself.

    Authentication failures mean one of two things: the application has no SCM token yet
    (`scm_token_missing`), or it has one that no longer works (`auth_failed`). Everything else
    is `unreachable`. The raw stderr is deliberately dropped: it can contain the URL with an
    embedded token.
    """
    text = (stderr or "").lower()
    if not any(hint in text for hint in _AUTH_HINTS):
        return "unreachable"
    return "auth_failed" if credential_configured else "scm_token_missing"


def _safe_detail(error: str) -> str:
    """A fixed, redacted explanation for the frontend (no raw git output)."""
    return {
        "auth_failed": "Authentication failed — the configured SCM token may be invalid or "
                       "expired",
        "scm_token_missing": "This repository needs authentication — configure an SCM token "
                             "for the application",
        "unreachable": "Repository unavailable",
    }.get(error, "")


def _version_key(tag: str) -> tuple:
    m = _SEMVER.match(tag.strip())
    return tuple(int(x) for x in m.groups()) if m else (0, 0, 0)


def _sort_tags(tags: List[str]) -> List[str]:
    """Semver tags first in descending order, the rest (release-2024, nightly...) sorted
    alphabetically afterwards."""
    semver = sorted((t for t in tags if _SEMVER.match(t)), key=_version_key, reverse=True)
    others = sorted(t for t in tags if not _SEMVER.match(t))
    return (semver + others)[:MAX_TAGS]


def probe(repo: str, timeout: float = DEFAULT_TIMEOUT,
          refresh: bool = False, env: Optional[Dict[str, str]] = None,
          credential_configured: bool = False) -> Dict[str, Any]:
    """Return `{"ok", "branch", "branches", "tags", "version", "error"}`; never raises.

    When `ok=False`, `error` explains why (`no_repo` / `unreachable` / `scm_token_missing` /
    `auth_failed`), and the frontend prompts accordingly.
    """
    repo = (repo or "").strip()
    if not repo:
        return {"ok": False, "branch": "", "branches": [], "tags": [], "version": "",
                "error": "no_repo"}

    now = time.monotonic()
    if not refresh:
        hit = _CACHE.get(repo)
        if hit and now - hit[0] < CACHE_TTL:
            return hit[1]

    # Do not add --heads/--tags: with them git no longer prints the
    # `ref: refs/heads/x HEAD` line (HEAD is outside the filter range) and the default branch
    # becomes undetectable. Fetching everything at once is the simplest.
    stdout, stderr, code = _run_git(["ls-remote", "--symref", repo], timeout, extra_env=env)
    if code != 0:
        error = _classify_git_error(stderr, credential_configured)
        return {"ok": False, "branch": "", "branches": [], "tags": [], "version": "",
                "error": error, "detail": _safe_detail(error)}

    branch = ""
    tags: List[str] = []
    branches: List[str] = []
    for line in stdout.splitlines():
        # Looks like: ref: refs/heads/main\tHEAD
        if line.startswith("ref:") and line.endswith("HEAD"):
            ref = line[4:].split("\t")[0].strip()
            if ref.startswith("refs/heads/"):
                branch = ref[len("refs/heads/"):]
            continue
        parts = line.split("\t")
        if len(parts) != 2:
            continue
        ref = parts[1].strip()
        if ref.startswith("refs/tags/") and not ref.endswith("^{}"):
            tags.append(ref[len("refs/tags/"):])
        elif ref.startswith("refs/heads/"):
            branches.append(ref[len("refs/heads/"):])

    ordered = _sort_tags(tags)
    semver = [t for t in ordered if _SEMVER.match(t)]
    result: Dict[str, Any] = {
        "ok": True,
        "branch": branch,
        "branches": _sort_branches(branches, branch),
        "tags": ordered,
        "version": semver[0].lstrip("vV") if semver else "",
        "error": "",
    }
    _CACHE[repo] = (now, result)
    return result


def normalize_version(version: str) -> str:
    """Coerce a probed tag into a shape default_version accepts."""
    v = (version or "").strip()
    return v if v else ""


def _sort_branches(branches: List[str], default: str) -> List[str]:
    """The default branch first, the rest alphabetical, capped at MAX_BRANCHES."""
    seen: List[str] = []
    if default and default in branches:
        seen.append(default)
    seen += sorted(b for b in branches if b not in seen)
    return seen[:MAX_BRANCHES]


def validate_build_file(path: str) -> str:
    """Normalise and validate a repository-relative build-file path; raise ValueError.

    The path is joined to a clone checkout, so it must stay inside the repository root:
    no absolute paths, no drive letters, no `..`, no backslashes, no NUL.
    """
    path = (path or "").strip()
    if not path:
        return ""
    if "\x00" in path:
        raise ValueError("Build file path contains an invalid character")
    if "\\" in path:
        raise ValueError("Build file path must use forward slashes (/)")
    if path.startswith("/"):
        raise ValueError("Build file path must be relative to the repository root")
    if len(path) > 200:
        raise ValueError("Build file path may be at most 200 characters")
    parts = [p for p in path.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise ValueError("Build file path cannot contain '..'")
    return "/".join(parts)


# Files whose version is a top-level JSON `version` key.
_JSON_BUILD_FILES = ("package.json", "composer.json", "manifest.json", "bower.json")

# TOML manifests -> the sections that may declare `version = "..."`. Section-aware on
# purpose: in Cargo.toml every `[dependencies.*]` block carries a `version` too.
_TOML_BUILD_FILES = {
    "cargo.toml": ("package", "workspace.package"),
    "pyproject.toml": ("project", "tool.poetry", "tool.pdm"),
}

# .NET SDK-style projects: `<Version>` / `<VersionPrefix>` in any PropertyGroup.
_MSBUILD_SUFFIXES = (".csproj", ".fsproj", ".vbproj")

# Files whose first non-empty line is the version (`VERSION` matches after lowercasing).
_PLAIN_VERSION_FILES = ("version", "version.txt", "version.yml", "version.yaml", ".version")

_GRADLE_VERSION = re.compile(r"""^\s*version\s*(?:=|\s)\s*['"]([^'"]+)['"]""", re.MULTILINE)
_GRADLE_BARE_VERSION = re.compile(
    r"""^\s*version\s*=\s*(\d+(?:\.\d+)*[0-9A-Za-z.\-+]*)""", re.MULTILINE)
_SETUP_VERSION = re.compile(r"""(?:^|[(,])\s*version\s*=\s*['"]([^'"]+)['"]""", re.MULTILINE)
_KEY_VALUE_VERSION = re.compile(r"""^version\s*[=:]\s*(.+)$""", re.IGNORECASE)
_TOML_VERSION = re.compile(r"""^version\s*=\s*["']([^"']+)["']""")
_YAML_VERSION = re.compile(r"""^version\s*:\s*['"]?([^'"\s#]+)""", re.MULTILINE)
_DOCKER_LABEL = re.compile(
    r"""^\s*LABEL\s+version\s*=\s*["']?([^"'\s]+)""", re.MULTILINE | re.IGNORECASE)


def parse_version(path: str, content: str) -> str:
    """Extract a version from a build file's text by file name; '' when unknown/unparseable.

    Recognised by base name (case-insensitive), so `server/pom.xml` reads like `pom.xml`:

        package.json / composer.json / manifest.json / bower.json   JSON `version`
        pom.xml                                                     `<project><version>`
        build.gradle / build.gradle.kts                             `version = "1.2.3"`
        gradle.properties                                           `version=1.2.3`
        Cargo.toml / pyproject.toml                                 `version` in its section
        setup.py / setup.cfg                                        `version = "1.2.3"`
        Chart.yaml / pubspec.yaml                                   top-level `version:`
        *.csproj / *.fsproj / *.vbproj                              `<Version>`/`<VersionPrefix>`
        Dockerfile / Containerfile                                  `LABEL version=`
        version / version.txt / version.yml / VERSION               first non-empty line

    Anything else returns '', and the caller falls back to "type the version yourself".
    """
    base = os.path.basename(path).lower()
    text = (content or "").lstrip("\ufeff")
    if base in _JSON_BUILD_FILES:
        return _json_version(text)
    if base == "pom.xml":
        return _pom_version(text)
    if base in ("build.gradle", "build.gradle.kts"):
        return _gradle_version(text)
    if base == "gradle.properties":
        return _key_value_version(text, "")
    if base in _TOML_BUILD_FILES:
        return _toml_version(text, _TOML_BUILD_FILES[base])
    if base == "setup.py":
        return _first_group(_SETUP_VERSION, text)
    if base == "setup.cfg":
        return _key_value_version(text, "metadata")
    if base in ("chart.yaml", "chart.yml", "pubspec.yaml", "pubspec.yml"):
        return _first_group(_YAML_VERSION, text)
    if base.endswith(_MSBUILD_SUFFIXES):
        return _msbuild_version(text)
    if base in ("dockerfile", "containerfile") or base.startswith("dockerfile."):
        return _first_group(_DOCKER_LABEL, text)
    if base in _PLAIN_VERSION_FILES:
        return _first_line(text)
    return ""


def _json_version(content: str) -> str:
    try:
        data = json.loads(content.lstrip("\ufeff"))
    except (ValueError, TypeError):
        return ""
    version = data.get("version") if isinstance(data, dict) else None
    return str(version).strip() if isinstance(version, str) else ""


def _pom_version(content: str) -> str:
    """Read `<project><version>`; a `${revision}` placeholder resolves via `<properties>`."""
    try:
        from xml.etree import ElementTree as ET
        root = ET.fromstring(content)
    except ET.ParseError:
        return ""

    def local(tag: str) -> str:
        return tag.rsplit("}", 1)[-1] if "}" in tag else tag

    if local(root.tag) != "project":
        return ""
    props: Dict[str, str] = {}
    version = ""
    for child in root:
        tag = local(child.tag)
        if tag == "properties":
            for prop in child:
                props[local(prop.tag)] = (prop.text or "").strip()
        elif tag == "version":
            version = (child.text or "").strip()
    if version.startswith("${") and version.endswith("}"):
        version = props.get(version[2:-1], "")
    return version


def _first_group(pattern: "re.Pattern", content: str) -> str:
    match = pattern.search(content or "")
    return match.group(1).strip() if match else ""


def _first_line(content: str) -> str:
    for line in (content or "").splitlines():
        if line.strip():
            return line.strip()
    return ""


def _gradle_version(content: str) -> str:
    """`version = "1.2.3"` in Groovy or Kotlin DSL; a bare number (`version = 1.0`) too."""
    return _first_group(_GRADLE_VERSION, content) or _first_group(_GRADLE_BARE_VERSION, content)


def _key_value_version(content: str, section: str) -> str:
    """`version=1.2.3` from a properties / ini file, optionally only inside `[section]`."""
    current = ""
    for line in (content or "").splitlines():
        text = line.strip()
        if not text or text[0] in "#;!":
            continue
        if text.startswith("[") and text.endswith("]"):
            current = text[1:-1].strip().lower()
            continue
        if section and current != section:
            continue
        match = _KEY_VALUE_VERSION.match(text)
        if match:
            return match.group(1).strip().strip("'\"")
    return ""


def _toml_version(content: str, sections: Tuple[str, ...]) -> str:
    """`version = "1.2.3"` inside one of `sections` -- never a dependency's own version."""
    current = ""
    for line in (content or "").splitlines():
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        if text.startswith("[") and text.endswith("]"):
            current = text[1:-1].strip().lower()
            continue
        if current not in sections:
            continue
        match = _TOML_VERSION.match(text)
        if match:
            return match.group(1).strip()
    return ""


def _msbuild_version(content: str) -> str:
    """`<Version>` (then `<VersionPrefix>`) from an MSBuild project file."""
    try:
        from xml.etree import ElementTree as ET
        root = ET.fromstring(content)
    except ET.ParseError:
        return ""
    for wanted in ("Version", "VersionPrefix"):
        for node in root.iter():
            local = node.tag.rsplit("}", 1)[-1] if "}" in node.tag else node.tag
            if local == wanted and (node.text or "").strip():
                return node.text.strip()
    return ""


def strip_snapshot(version: str) -> str:
    """Drop a Maven-style `-SNAPSHOT` suffix from a version read for the release prefill.

    `1.2.3-SNAPSHOT` -> `1.2.3`; case-insensitive and tolerant of `.` / `_` separators. A
    version that is nothing but SNAPSHOT is returned unchanged so the caller reports
    `no_version` instead of prefilling an empty box.
    """
    v = (version or "").strip()
    match = re.match(r"^(.*?)[-_.]?snapshot$", v, re.IGNORECASE)
    if match and match.group(1).strip():
        return match.group(1).strip()
    return v


def read_file_version(repo: str, branch: str, path: str,
                      timeout: float = READ_FILE_TIMEOUT,
                      extra_env: Optional[Dict[str, str]] = None,
                      credential_configured: bool = False) -> Dict[str, Any]:
    """Read the build file on a branch and return its version. Never raises.

    A shallow single-branch clone into a throwaway directory is the only reliable way to read
    a file at a specific ref: `git archive --remote` is disabled on most hosts and `ls-remote`
    cannot read file contents. The clone is removed afterwards.

    Errors are reported, not thrown, exactly like `probe()`: the release dialog must degrade
    to "type the version yourself" instead of failing.
    """
    result: Dict[str, Any] = {"ok": False, "file": path, "branch": branch, "version": "",
                              "error": "", "detail": ""}
    try:
        path = validate_build_file(path)
    except ValueError as exc:
        result["error"] = "bad_path"
        result["detail"] = str(exc)
        return result
    if not path:
        result["error"] = "no_file"
        return result
    branch = (branch or "").strip()
    if not branch:
        result["error"] = "no_branch"
        return result
    repo = (repo or "").strip()
    if not repo:
        result["error"] = "no_repo"
        return result

    from .workflow_source import validate_repo_url

    try:
        repo = validate_repo_url(repo)
    except ValueError as exc:
        result["error"] = "bad_repo"
        result["detail"] = str(exc)
        return result

    tmp = tempfile.mkdtemp(prefix="cf-buildfile-")
    env = _base_env(extra_env)
    try:
        proc = subprocess.run(
            ["git", "clone", "--depth", "1", "--single-branch", "--branch", branch,
             repo, tmp],
            capture_output=True, text=True, timeout=timeout, env=env,
            stdin=subprocess.DEVNULL, check=False,
        )
    except subprocess.TimeoutExpired:
        shutil.rmtree(tmp, ignore_errors=True)
        result["error"] = "timeout"
        result["detail"] = "Clone timed out"
        return result
    except OSError as exc:
        shutil.rmtree(tmp, ignore_errors=True)
        result["error"] = "read_failed"
        result["detail"] = str(exc)
        return result
    if proc.returncode != 0:
        shutil.rmtree(tmp, ignore_errors=True)
        result["error"] = _classify_git_error(proc.stderr, credential_configured)
        result["detail"] = _safe_detail(result["error"])
        return result

    try:
        root_real = os.path.realpath(tmp)
        target = os.path.realpath(os.path.join(tmp, path))
        if target != root_real and not target.startswith(root_real + os.sep):
            result["error"] = "bad_path"
            return result
        if not os.path.isfile(target):
            result["error"] = "not_found"
            return result
        if os.path.getsize(target) > MAX_BUILD_FILE_BYTES:
            result["error"] = "too_large"
            return result
        with open(target, "rb") as fh:
            raw = fh.read(MAX_BUILD_FILE_BYTES + 1)
        version = strip_snapshot(parse_version(path, raw.decode("utf-8", errors="replace")))
        if not version:
            result["error"] = "no_version"
            return result
        result["ok"] = True
        result["version"] = version
        return result
    except OSError as exc:
        result["error"] = "read_failed"
        result["detail"] = str(exc)
        return result
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
