#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""clearflight_jenkins_log_extract (custom module): pull keyword values out of a Jenkins log.

Given a Jenkins console log (file in the workspace, inline text, or fetched from Jenkins)
and a set of keywords, extract the value that follows each keyword and return it as a
clean register value for downstream steps:

    - name: build
      module: clearflight_jenkins_executor
      args: {url: "{{ jenkins_url }}", user: "{{ cred.jenkins.user }}",
             api_token: "{{ cred.jenkins.api_token }}", job: platform/payments/service}
      register: jk

    - name: purl
      module: clearflight_jenkins_log_extract
      args:
        log_file: "{{ jk.console_log }}"     # or url + job + build_number
        keywords: [purl]                     # matches purl=... / purl: ... / "purl": "..."
      register: meta

    - name: show
      module: debug
      args: {msg: "purl={{ meta.purl }}"}    # also available as {{ meta.values.purl }}

With a mapping you can give a custom regular expression per keyword (the first capturing
group, or the group named `value`, is returned; a pattern without groups returns the whole
match). The value is returned as the top-level key named after the keyword as well as under
`values`, so both `{{ meta.purl }}` and `{{ meta.values['my-key'] }}` work.

Design notes (stdlib only, identical on both backends):

- **Sources.** `log_file` is the usual path when `clearflight_jenkins_executor` already wrote
  the console into the workspace (`{{ jk.console_log }}`), so no second Jenkins call is made.
  `url` + `job` + `build_number` fetches `consoleText` directly when only a build number is
  known. `log_text` accepts inline text or a register value. `log_file` must stay inside the
  workspace.
- **Auto matching.** For a bare keyword the module accepts JSON/quoted `"key": "value"` and
  `key=value` / `key: value` / `key=>value` / `key:=value` lines, case-insensitively by
  default; ANSI colour sequences are stripped first. Values are trimmed of surrounding
  quotes and trailing `,` / `;`. Anything else (spacing, multi-word values, special layouts)
  is a one-line custom regex, e.g. `{purl: 'purl[:=]\\s*(\\S+)'}`.
- **Repeated matches.** `counts` gives the number of matches, `prefer` picks `last`
  (default) or `first` for the main value, and `matches` carries the last `max_matches`
  values in log order. `lines` gives the chosen line number.
- **Missing values.** By default a missing keyword fails the step with its name in `msg`
  instead of handing an empty string downstream; set `fail_on_missing: false` (or
  `required: false` per keyword) to report it in `missing`, or supply a `default`.
- **Secrets.** The Jenkins token is only used for the request; it is never returned or put
  in an error message. Extracted values are persisted as ordinary register data and are
  subject to the engine's normal redaction of registered credentials.
"""
from __future__ import annotations

import base64
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Tuple

DOCUMENTATION = """
module: clearflight_jenkins_log_extract
short_description: Extract the values of named keywords from a Jenkins console log
description:
  - "Reads a Jenkins console log from a workspace file (C(log_file), e.g.
    C({{ jk.console_log }}) written by C(clearflight_jenkins_executor)), inline text
    (C(log_text)), or directly from Jenkins (C(url) + C(job) + C(build_number)) and extracts
    the value of each requested keyword."
  - "A bare keyword uses a built-in matcher for C(key=value), C(key: value), C(key=>value),
    C(key:=value) and JSON-style quoted pairs; a mapping value is a custom regular expression
    (first capturing group, or a group named C(value), is returned)."
  - "Read-only, always returns changed=false. Each extracted value is returned under its own
    top-level key (C({{ reg.purl }})) and under C(values) (C({{ reg.values['my-key'] }}))."
  - "Fails when a keyword has no match unless C(fail_on_missing) is false or that keyword sets
    C(required: false) or a C(default)."
options:
  keywords:
    description: 'Keywords to extract. A string (comma/newline separated), a list of names
      (or {name: ..., pattern: ...} items), or a mapping {name: regex} where an empty/null
      regex uses the built-in matcher'
    type: raw
    required: true
  log_file:
    description: Console log file to read, relative to the workspace (or absolute inside it)
    type: str
    default: ""
  log_text:
    description: Inline log text instead of a file or Jenkins request (takes precedence over log_file)
    type: str
    default: ""
  url:
    description: Jenkins base URL; with job and build_number, fetch the build consoleText directly
    type: str
    default: ""
  job:
    description: Jenkins job name when fetching from Jenkins (folder path with slashes)
    type: str
    default: ""
  build_number:
    description: Existing Jenkins build number to read the console from (0 = not fetching)
    type: int
    default: 0
  user:
    description: User name for HTTP basic auth when fetching from Jenkins
    type: str
    default: ""
  api_token:
    description: Jenkins API token (password for basic auth); never returned
    type: str
    default: ""
  verify_ssl:
    description: Verify the TLS certificate when fetching from Jenkins
    type: bool
    default: true
  prefer:
    description: Which occurrence becomes the returned value when a keyword matches several times
    type: str
    default: last
    choices: [last, first]
  case_sensitive:
    description: Match keywords and patterns case-sensitively
    type: bool
    default: false
  strip_ansi:
    description: Strip ANSI colour/style escape sequences before matching
    type: bool
    default: true
  fail_on_missing:
    description: Fail the step when a keyword has no match (override per keyword with required or default)
    type: bool
    default: true
  max_log_bytes:
    description: Refuse a log larger than this many bytes; 0 disables the cap
    type: int
    default: 50000000
  max_matches:
    description: How many matched values per keyword to keep in the matches map; 0 keeps none
    type: int
    default: 20
author: clearflight
"""

EXAMPLES = """
# 1) the usual pair: executor wrote the log into the workspace, extract purl from it
- name: jenkins
  module: clearflight_jenkins_executor
  credentials: [jenkins]
  args:
    url: "{{ jenkins_url }}"
    user: "{{ cred.jenkins.user }}"
    api_token: "{{ cred.jenkins.api_token }}"
    job: platform/payments/service
  register: jk

- name: extract
  needs: [jenkins]
  module: clearflight_jenkins_log_extract
  args:
    log_file: "{{ jk.console_log }}"
    keywords: [purl, version]
  register: meta

- name: publish
  needs: [extract]
  module: debug
  args: {msg: "purl={{ meta.purl }} version={{ meta.version }}"}

# 2) custom regex per keyword (mapping form); second keyword is optional
- name: extract
  module: clearflight_jenkins_log_extract
  args:
    log_file: "{{ jk.console_log }}"
    keywords:
      purl: 'PURL\\s*=\\s*(\\S+)'
      image:
        pattern: 'digest: (sha256:[0-9a-f]+)'
        required: false
        default: ""

# 3) read directly from Jenkins without a local log file
- name: extract
  module: clearflight_jenkins_log_extract
  credentials: [jenkins]
  args:
    url: "{{ jenkins_url }}"
    user: "{{ cred.jenkins.user }}"
    api_token: "{{ cred.jenkins.api_token }}"
    job: platform/payments/service
    build_number: 1042
    keywords: {purl: 'purl=([^\\s]+)'}
"""

RETURN = """
values:
  description: Mapping of keyword name to extracted value
  type: dict
  returned: always
missing:
  description: Keywords that matched nothing and had no default
  type: list
  returned: always
counts:
  description: Number of matches found per keyword
  type: dict
  returned: always
lines:
  description: Line number of the selected match per keyword (0 when none)
  type: dict
  returned: always
matches:
  description: Up to max_matches matched values per keyword, in log order
  type: dict
  returned: always
source:
  description: Where the log came from (file path, inline, or jenkins:<job>#<number>)
  type: str
  returned: always
log_lines:
  description: Number of lines in the log
  type: int
  returned: always
log_bytes:
  description: Size of the log in bytes
  type: int
  returned: always
msg:
  description: One-line summary; on failure names the keywords that were not found
  type: str
  returned: always
"""

# ---------------------------------------------------------------------------
# Compatibility shim: use the official AnsibleModule when ansible is available,
# otherwise a minimal stand-in. Do not modify this block.
# ---------------------------------------------------------------------------
try:
    from ansible.module_utils.basic import AnsibleModule
except ImportError:  # pragma: no cover - only used when ansible is absent

    def _load_args() -> dict:
        raw = os.environ.get("ANSIBLE_MODULE_ARGS", "")
        if not raw and not sys.stdin.isatty():
            raw = sys.stdin.read()
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except ValueError:
            return {}
        if isinstance(data, dict):
            return data.get("ANSIBLE_MODULE_ARGS") or data
        return {}

    class AnsibleModule:  # type: ignore[no-redef]
        """Minimal AnsibleModule: read args from stdin/env, emit JSON on stdout."""

        def __init__(self, argument_spec=None, supports_check_mode=False, **_kw):
            args = _load_args()
            self.check_mode = bool(args.get("_ansible_check_mode", False))
            self.params = {}
            for key, opt in (argument_spec or {}).items():
                opt = opt or {}
                if key not in args or args[key] is None:
                    if opt.get("required"):
                        self._emit(failed=True, msg=f"Missing required argument: {key}")
                    self.params[key] = opt.get("default")
                    continue
                val = args[key]
                if "choices" in opt and val not in opt["choices"]:
                    self._emit(failed=True, msg=f"{key} must be one of {opt['choices']}, got {val!r}")
                self.params[key] = val

        def _emit(self, **kw):
            kw.setdefault("changed", False)
            print(json.dumps(kw, ensure_ascii=False))
            raise SystemExit(1 if kw.get("failed") else 0)

        def exit_json(self, **kw):
            self._emit(failed=False, **kw)

        def fail_json(self, **kw):
            self._emit(failed=True, **kw)


# ---------------------------------------------------------------------------
# Pure helpers: keyword normalization, auto patterns, extraction, source reading
# ---------------------------------------------------------------------------

#: Fixed result keys. A keyword with one of these names is only exposed under `values`
#: (the backend also pops stdout/stderr/rc/msg/failed/changed before storing the register).
RESERVED_KEYS = {
    "changed", "failed", "msg", "rc", "stdout", "stderr", "invocation",
    "source", "keywords", "values", "missing", "counts", "lines", "matches",
    "log_lines", "log_bytes",
}

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


class ExtractError(Exception):
    """A failure with a user-facing message (nothing secret in it)."""


def _auto_pattern(keyword: str) -> str:
    """Regex for a bare keyword: quoted JSON pair or key separator + value on a line."""
    q = re.escape(keyword)
    return (
        r"""(?:["']%s["']\s*:\s*"(?P<q1>[^"\r\n]*)"|["']%s["']\s*:\s*'(?P<q2>[^'\r\n]*)'"""
        r"""|(?<![\w-])%s(?![\w-])\s*(?:=>|:=|=|:)\s*"""
        r"""(?:"(?P<v1>[^"\r\n]*)"|'(?P<v2>[^'\r\n]*)'|(?P<v3>[^\s]+)))""" % (q, q, q)
    )


def clean_value(text: Any) -> str:
    """Trim whitespace, one pair of surrounding quotes and trailing list punctuation."""
    value = str(text if text is not None else "").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        value = value[1:-1].strip()
    return value.rstrip(",;").strip()


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() not in ("", "0", "false", "no", "off")


def normalize_keywords(raw: Any, case_sensitive: bool = False) -> List[Dict[str, Any]]:
    """Turn the `keywords` argument into specs with compiled regexes.

    Accepted shapes: a string / list of names, a list of {name, pattern, ...} mappings, or
    a mapping {name: regex} (an empty regex means the auto matcher). Raises ExtractError
    for an empty list, duplicate names or an invalid regex.
    """
    if raw is None:
        raise ExtractError(
            "keywords is required (a name, a list of names, or a {name: regex} mapping)")
    entries: List[Tuple[str, Dict[str, Any]]] = []
    if isinstance(raw, str):
        for name in [x.strip() for x in re.split(r"[,\n]", raw) if x.strip()]:
            entries.append((name, {}))
    elif isinstance(raw, (list, tuple)):
        for item in raw:
            if isinstance(item, str):
                for name in [x.strip() for x in re.split(r"[,\n]", item) if x.strip()]:
                    entries.append((name, {}))
            elif isinstance(item, dict):
                name = str(item.get("name") or item.get("keyword") or "").strip()
                if not name:
                    raise ExtractError(f"each keywords list item needs a name: {item!r}")
                opts = {k: v for k, v in item.items() if k not in ("name", "keyword")}
                entries.append((name, opts))
            else:
                raise ExtractError(f"keywords list items must be names or mappings, got {item!r}")
    elif isinstance(raw, dict):
        for key, value in raw.items():
            name = str(key).strip()
            if not name:
                raise ExtractError("keyword names must not be empty")
            if value is None or value == "":
                opts = {}
            elif isinstance(value, str):
                opts = {"pattern": value}
            elif isinstance(value, dict):
                opts = dict(value)
            else:
                raise ExtractError(
                    f"keyword {name!r} expects a regex string or an options mapping, got {value!r}")
            entries.append((name, opts))
    else:
        raise ExtractError(f"keywords must be a string, list or mapping, got {type(raw).__name__}")

    if not entries:
        raise ExtractError("keywords is empty")
    flags = 0 if case_sensitive else re.IGNORECASE
    specs: List[Dict[str, Any]] = []
    seen = set()
    for name, opts in entries:
        if name in seen:
            raise ExtractError(f"duplicate keyword: {name!r}")
        seen.add(name)
        pattern = opts.get("pattern")
        auto = pattern is None or not str(pattern).strip()
        if auto:
            regex = re.compile(_auto_pattern(name), flags)
            group = None
        else:
            try:
                regex = re.compile(str(pattern), flags)
            except re.error as exc:
                raise ExtractError(f"invalid regex for keyword {name!r}: {exc}") from None
            group = opts.get("group")
            if group is not None:
                try:
                    group = int(group)
                except (TypeError, ValueError):
                    raise ExtractError(
                        f"group for keyword {name!r} must be an integer, got {group!r}") from None
                if group < 0 or group > regex.groups:
                    raise ExtractError(
                        f"group {group} for keyword {name!r} is out of range "
                        f"(the pattern has {regex.groups} capturing group(s))")
        required = opts.get("required")
        if required is not None:
            required = _truthy(required)
        default = opts.get("default")
        if default is not None:
            default = str(default)
        specs.append({
            "name": name, "regex": regex, "auto": auto, "group": group,
            "required": required, "default": default,
        })
    return specs


def _pick_value(match: "re.Match[str]", spec: Dict[str, Any]) -> str:
    if spec["auto"]:
        for value in match.groups():
            if value is not None:
                return value
        return ""
    group = spec["group"]
    if group is None:
        if "value" in match.re.groupindex:
            return match.group("value") or ""
        group = 1 if match.re.groups >= 1 else 0
    try:
        return match.group(group) or ""
    except IndexError:  # pragma: no cover - group range is validated in normalize_keywords
        return ""


def extract_from_lines(lines: List[str], specs: List[Dict[str, Any]], *,
                       prefer: str = "last", max_matches: int = 20,
                       strip_ansi: bool = True) -> Tuple[Dict[str, Dict[str, Any]], int]:
    """Scan log lines once and collect match statistics for every keyword spec."""
    stats: Dict[str, Dict[str, Any]] = {}
    keep = max(0, int(max_matches or 0))
    for spec in specs:
        stats[spec["name"]] = {
            "count": 0, "first": "", "first_line": 0, "last": "", "last_line": 0,
            "recent": deque(maxlen=keep) if keep else None,
        }
    line_count = 0
    for lineno, raw_line in enumerate(lines, 1):
        line_count = lineno
        if not raw_line:
            continue
        line = _ANSI.sub("", raw_line) if strip_ansi else raw_line
        for spec in specs:
            for match in spec["regex"].finditer(line):
                value = clean_value(_pick_value(match, spec))
                if not value:
                    continue
                st = stats[spec["name"]]
                st["count"] += 1
                if st["count"] == 1:
                    st["first"] = value
                    st["first_line"] = lineno
                st["last"] = value
                st["last_line"] = lineno
                if st["recent"] is not None:
                    st["recent"].append(value)
    return stats, line_count


def build_results(specs: List[Dict[str, Any]], stats: Dict[str, Dict[str, Any]],
                  prefer: str = "last") -> Dict[str, Any]:
    """Shape the selected value, missing list and per-keyword facts."""
    values: Dict[str, str] = {}
    missing: List[str] = []
    failing: List[str] = []
    counts: Dict[str, int] = {}
    lines: Dict[str, int] = {}
    matches: Dict[str, List[str]] = {}
    for spec in specs:
        name = spec["name"]
        st = stats.get(name) or {}
        count = int(st.get("count") or 0)
        counts[name] = count
        recent = st.get("recent")
        matches[name] = list(recent) if recent is not None else []
        if count:
            if prefer == "first":
                values[name] = str(st.get("first") or "")
                lines[name] = int(st.get("first_line") or 0)
            else:
                values[name] = str(st.get("last") or "")
                lines[name] = int(st.get("last_line") or 0)
        elif spec["default"] is not None:
            values[name] = str(spec["default"])
            lines[name] = 0
        else:
            values[name] = ""
            lines[name] = 0
            missing.append(name)
            if spec["required"] is None or spec["required"]:
                failing.append(name)
    return {"values": values, "missing": missing, "failing": failing,
            "counts": counts, "lines": lines, "matches": matches}


def job_path_for(job: str) -> str:
    """`platform/payments/service` -> `/job/platform/job/payments/job/service`."""
    raw = str(job or "").strip()
    if raw.lower().startswith(("http://", "https://")):
        raise ExtractError(f"job takes a name, not a URL: {raw!r} (put the host in url)")
    parts = [p for p in raw.strip("/").split("/") if p and p.lower() != "job"]
    if not parts:
        raise ExtractError("job is required when reading from Jenkins")
    return "".join(f"/job/{urllib.parse.quote(p, safe='')}" for p in parts)


def explain_http(exc: urllib.error.HTTPError, job: str) -> str:
    code = int(getattr(exc, "code", 0) or 0)
    if code == 401:
        return ("Jenkins rejected the credentials (401). Check user / api_token: the password "
                "must be an API token, not the account password")
    if code == 403:
        return "Jenkins returned 403: the account may not read this job or its console log"
    if code == 404:
        return (f"Jenkins returned 404 for job {job!r} build's consoleText: check the job "
                "name/folders and the build number")
    if code >= 500:
        return f"Jenkins returned {code} (server error) while reading the console log"
    return f"Jenkins returned HTTP {code}: {getattr(exc, 'reason', '')}"


def fetch_console(url: str, job: str, build_number: int, user: str = "", api_token: str = "",
                  verify_ssl: bool = True, max_bytes: int = 0) -> str:
    """Fetch `consoleText` of a Jenkins build with optional basic auth and bounded size."""
    base = str(url or "").strip().rstrip("/")
    if not base.lower().startswith(("http://", "https://")):
        raise ExtractError(f"url must start with http:// or https://, got {url!r}")
    try:
        number = int(build_number)
    except (TypeError, ValueError):
        number = 0
    if number <= 0:
        raise ExtractError("build_number must be a positive integer when reading from Jenkins")
    job_path = job_path_for(job)
    path = f"{job_path}/{number}/consoleText"
    req = urllib.request.Request(base + path, method="GET")
    if user or api_token:
        raw = f"{user}:{api_token}".encode("utf-8")
        req.add_header("Authorization", "Basic " + base64.b64encode(raw).decode("ascii"))
    handler = urllib.request.HTTPSHandler(context=ssl.create_default_context())
    if base.lower().startswith("https://") and not verify_ssl:
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        handler = urllib.request.HTTPSHandler(context=context)
    opener = urllib.request.build_opener(handler)
    try:
        with opener.open(req, timeout=120) as resp:
            data = resp.read(int(max_bytes) + 1) if max_bytes and max_bytes > 0 else resp.read()
    except urllib.error.HTTPError as exc:
        raise ExtractError(explain_http(exc, job)) from None
    except urllib.error.URLError as exc:
        raise ExtractError(f"Cannot reach Jenkins at {base}: {exc.reason}") from None
    except Exception as exc:  # noqa: BLE001 - surface a clean message without the token
        raise ExtractError(f"Cannot read Jenkins console log: {type(exc).__name__}: {exc}") from None
    if max_bytes and max_bytes > 0 and len(data) > max_bytes:
        raise ExtractError(
            f"Jenkins console log for {job} #{number} is larger than max_log_bytes={max_bytes}")
    return data.decode("utf-8", "replace")


def _workspace() -> Path:
    return Path(os.environ.get("CLEARFLIGHT_WORKSPACE") or os.getcwd()).resolve()


def resolve_log_file(workspace: Path, log_file: str) -> Tuple[Path, str]:
    """Resolve a workspace log path; return (absolute path, workspace-relative label)."""
    raw = str(log_file or "").strip()
    if not raw:
        raise ExtractError("log_file is empty")
    p = Path(raw).expanduser()
    target = (p if p.is_absolute() else workspace / p).resolve()
    if target != workspace and workspace not in target.parents:
        raise ExtractError(f"log_file must stay inside the workspace: {raw!r}")
    if not target.is_file():
        raise ExtractError(f"log_file not found: {raw!r}")
    try:
        label = target.relative_to(workspace).as_posix()
    except ValueError:  # pragma: no cover - guarded by the parents check
        label = raw
    return target, label


def read_log_file(path: Path, max_bytes: int = 0) -> str:
    size = path.stat().st_size
    if max_bytes and max_bytes > 0 and size > max_bytes:
        raise ExtractError(
            f"log file {path.name} is {size} bytes, above max_log_bytes={max_bytes}")
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise ExtractError(f"cannot read log_file {path.name}: {exc}") from None


def _build_number(params: Dict[str, Any]) -> int:
    raw = params.get("build_number")
    try:
        return int(raw or 0)
    except (TypeError, ValueError):
        raise ExtractError(f"build_number must be an integer, got {raw!r}") from None


def describe_source(params: Dict[str, Any]) -> str:
    """Cheap source label for check mode / errors without reading or fetching anything."""
    if str(params.get("log_text") or "") != "":
        return "inline"
    if str(params.get("log_file") or "").strip():
        return f"file:{str(params.get('log_file')).strip()}"
    url = str(params.get("url") or "").strip()
    job = str(params.get("job") or "").strip()
    number = _build_number(params)
    if url or job or number:
        if not url or not job or number <= 0:
            raise ExtractError(
                "reading from Jenkins needs url, job and a positive build_number "
                "(or use log_file / log_text)")
        return f"jenkins:{job}#{number}"
    raise ExtractError(
        "no log source: give log_file (e.g. {{ jk.console_log }}), log_text, "
        "or url + job + build_number")


def load_source(params: Dict[str, Any], max_bytes: int = 0) -> Tuple[str, str]:
    """Read the log text and return (text, source label)."""
    text_arg = params.get("log_text")
    if text_arg is not None and str(text_arg) != "":
        return str(text_arg), "inline"
    log_file = str(params.get("log_file") or "").strip()
    if log_file:
        path, label = resolve_log_file(_workspace(), log_file)
        return read_log_file(path, max_bytes), f"file:{label}"
    url = str(params.get("url") or "").strip()
    job = str(params.get("job") or "").strip()
    number = _build_number(params)
    if url or job or number:
        if not url or not job or number <= 0:
            raise ExtractError(
                "reading from Jenkins needs url, job and a positive build_number "
                "(or use log_file / log_text)")
        text = fetch_console(url, job, number, user=str(params.get("user") or ""),
                             api_token=str(params.get("api_token") or ""),
                             verify_ssl=_truthy(params.get("verify_ssl", True)),
                             max_bytes=max_bytes)
        return text, f"jenkins:{job}#{number}"
    raise ExtractError(
        "no log source: give log_file (e.g. {{ jk.console_log }}), log_text, "
        "or url + job + build_number")


def build_payload(source: str, specs: List[Dict[str, Any]], shaped: Dict[str, Any],
                  log_lines: int, log_bytes: int) -> Dict[str, Any]:
    """Fixed result keys plus one top-level key per keyword when it is not reserved."""
    payload: Dict[str, Any] = {
        "source": source,
        "keywords": [s["name"] for s in specs],
        "values": shaped["values"],
        "missing": shaped["missing"],
        "counts": shaped["counts"],
        "lines": shaped["lines"],
        "matches": shaped["matches"],
        "log_lines": int(log_lines),
        "log_bytes": int(log_bytes),
    }
    for spec in specs:
        name = spec["name"]
        if name not in RESERVED_KEYS:
            payload[name] = shaped["values"][name]
    return payload


def main() -> None:
    module = AnsibleModule(
        argument_spec={
            "keywords": {"type": "raw", "required": True},
            "log_file": {"type": "str", "default": ""},
            "log_text": {"type": "str", "default": ""},
            "url": {"type": "str", "default": ""},
            "job": {"type": "str", "default": ""},
            "build_number": {"type": "int", "default": 0},
            "user": {"type": "str", "default": ""},
            "api_token": {"type": "str", "default": ""},
            "verify_ssl": {"type": "bool", "default": True},
            "prefer": {"type": "str", "default": "last", "choices": ["last", "first"]},
            "case_sensitive": {"type": "bool", "default": False},
            "strip_ansi": {"type": "bool", "default": True},
            "fail_on_missing": {"type": "bool", "default": True},
            "max_log_bytes": {"type": "int", "default": 50000000},
            "max_matches": {"type": "int", "default": 20},
        },
        supports_check_mode=True,
    )
    p = module.params
    prefer = str(p.get("prefer") or "last")
    max_bytes = int(p.get("max_log_bytes") or 0)
    max_matches = int(p.get("max_matches") or 0)

    try:
        specs = normalize_keywords(p.get("keywords"), _truthy(p.get("case_sensitive")))
        source = describe_source(p)
    except ExtractError as exc:
        module.fail_json(msg=str(exc), changed=False)
        return

    names = [s["name"] for s in specs]
    if module.check_mode:
        empty = {n: "" for n in names}
        payload = build_payload(source, specs, {
            "values": empty, "missing": [], "failing": [],
            "counts": {n: 0 for n in names}, "lines": {n: 0 for n in names},
            "matches": {n: [] for n in names},
        }, 0, 0)
        module.exit_json(changed=False,
                         msg=f"[check] would extract {', '.join(names)} from {source}",
                         **payload)
        return

    try:
        text, source = load_source(p, max_bytes)
    except ExtractError as exc:
        module.fail_json(msg=str(exc), changed=False)
        return

    lines = text.splitlines()
    stats, line_count = extract_from_lines(
        lines, specs, prefer=prefer, max_matches=max_matches,
        strip_ansi=_truthy(p.get("strip_ansi", True)))
    shaped = build_results(specs, stats, prefer=prefer)
    log_bytes = len(text.encode("utf-8"))
    payload = build_payload(source, specs, shaped, line_count, log_bytes)

    failing = shaped["failing"]
    if failing and _truthy(p.get("fail_on_missing", True)):
        module.fail_json(
            msg=f"keyword(s) not found in {source}: {', '.join(failing)}",
            changed=False, **payload)
        return

    found = len(specs) - len(shaped["missing"])
    msg = f"extracted {found}/{len(specs)} keyword(s) from {source}"
    if shaped["missing"]:
        msg += f" (missing: {', '.join(shaped['missing'])})"
    module.exit_json(changed=False, msg=msg, **payload)


if __name__ == "__main__":
    main()
