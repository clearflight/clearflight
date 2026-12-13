"""Custom modules (extension point): metadata model and discovery.

A custom module = a **single-file** script under ``modules/`` (``*.py`` / ``*.sh``); the file name
is the module name: ``clearflight_http_check.py`` -> write ``module: clearflight_http_check`` in the workflow.

    name: demo
    stages:
      - id: gate
        steps:
          - id: check
            module: clearflight_http_check
            args: { url: "https://example.com", status: 200 }

Modules themselves never enter the database, they are just **files on disk**; this module does
only three things:

1. Scan directories and turn files into :class:`ModuleInfo` (read-only, no import, no execution)
2. Statically extract the three ``DOCUMENTATION`` / ``EXAMPLES`` / ``RETURN`` doc blocks via AST
3. Provide ``is_custom(name)`` / ``find(name)`` to the engine and backend so custom modules can be
   scheduled

Security convention: scanning **parses but never executes**; a module only actually runs when a
workflow explicitly writes ``module: <name>``.
"""
from __future__ import annotations

import ast
import hashlib
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml
from pydantic import BaseModel, ConfigDict, Field

from .core.config import Settings, get_settings
from .core.logging import get_logger

_log = get_logger("clearflight.modules")

# File suffixes treated as modules (directories are not recursed into)
MODULE_SUFFIXES = (".py", ".sh", ".bash")

# Doc blocks: the three-part module documentation convention from the ansible community
DOC_KEYS = ("DOCUMENTATION", "EXAMPLES", "RETURN")

_CACHE_TTL = 10.0


class ModuleInfo(BaseModel):
    """Description of a custom module (a read-only projection of the file on disk)."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field("", description="Module name (file name without the suffix)")
    path: str = Field("", description="Absolute path of the file")
    dir: str = Field("", description="Scanned directory it belongs to")
    kind: str = Field("python", description="python | shell | other")
    interpreter: str = Field("", description="Interpreter from the shebang; empty = default")
    short_description: str = Field("", description="DOCUMENTATION.short_description")
    has_docs: bool = Field(False, description="Whether a parsable DOCUMENTATION block exists")
    #: `x-clearflight-context: true` in DOCUMENTATION: the module wants the run context bundle that the
    #: engine writes next to the run (see af/script_context.py). Declared by the module rather
    #: than hard-coded in the engine, so a future module can opt in without touching it.
    wants_context: bool = Field(False, description="Whether the module asks for the run context")
    syntax_ok: bool = Field(True, description="Whether the python module can be parsed by AST")
    size: int = 0
    mtime_ns: int = 0


# ---------------------------------------------------------------- metadata extraction


def _shebang(text: str) -> str:
    """Extract the interpreter from the shebang (``#!/usr/bin/python3`` -> ``/usr/bin/python3``)."""
    first = text.split("\n", 1)[0].strip() if text else ""
    if not first.startswith("#!"):
        return ""
    return first[2:].strip()


def _const_docs(tree: ast.Module) -> Dict[str, str]:
    """Find module-level constant assignments like ``DOCUMENTATION = '''...'''`` in the AST."""
    out: Dict[str, str] = {}
    for node in tree.body:
        targets: List[ast.expr] = []
        value: Optional[ast.expr] = None
        if isinstance(node, ast.Assign):
            targets, value = list(node.targets), node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        if not isinstance(value, ast.Constant) or not isinstance(value.value, str):
            continue
        for t in targets:
            if isinstance(t, ast.Name) and t.id in DOC_KEYS:
                out[t.id] = value.value
    return out


def parse_module_meta(path: str | Path) -> ModuleInfo:
    """Parse one module file into ModuleInfo (read-only, no import, no execution)."""
    p = Path(path).expanduser()
    try:
        text = p.read_text(encoding="utf-8")
        st = p.stat()
    except (OSError, UnicodeDecodeError) as exc:
        return ModuleInfo(name=p.stem, path=str(p), dir=str(p.parent),
                          syntax_ok=False, short_description=f"Read failed: {exc}")

    suffix = p.suffix.lower()
    kind = "python" if suffix == ".py" else ("shell" if suffix in (".sh", ".bash") else "other")
    info = ModuleInfo(
        name=p.stem,
        path=str(p.resolve()),
        dir=str(p.parent.resolve()),
        kind=kind,
        interpreter=_shebang(text),
        size=st.st_size,
        mtime_ns=st.st_mtime_ns,
    )

    if kind != "python":
        # shell modules have no AST, so only one description line can be scraped from comments
        for line in text.split("\n")[:12]:
            s = line.strip().lstrip("#").strip()
            if s.lower().startswith("short_description:"):
                info.short_description = s.split(":", 1)[1].strip()
                info.has_docs = True
                break
        return info

    try:
        tree = ast.parse(text, filename=str(p))
    except SyntaxError as exc:
        info.syntax_ok = False
        info.short_description = f"Syntax error: line {exc.lineno}"
        return info

    docs = _const_docs(tree)
    raw = docs.get("DOCUMENTATION", "")
    if raw:
        try:
            doc = yaml.safe_load(raw)
            if isinstance(doc, dict):
                info.short_description = str(doc.get("short_description") or "").strip()
                info.has_docs = bool(info.short_description)
                info.wants_context = bool(doc.get("x-clearflight-context"))
        except yaml.YAMLError as exc:
            info.short_description = f"Failed to parse DOCUMENTATION: {exc}"
    return info


def read_module_docs(path: str | Path) -> Dict[str, Any]:
    """Read all three doc blocks (used by the detail endpoint); returns {} when parsing fails."""
    p = Path(path).expanduser()
    if p.suffix.lower() != ".py":
        return {}
    try:
        tree = ast.parse(p.read_text(encoding="utf-8"), filename=str(p))
    except (OSError, SyntaxError):
        return {}
    out: Dict[str, Any] = {}
    for key, raw in _const_docs(tree).items():
        if key == "EXAMPLES":
            out["examples"] = raw
            continue
        try:
            out["documentation" if key == "DOCUMENTATION" else "returns"] = yaml.safe_load(raw)
        except yaml.YAMLError as exc:
            out["documentation" if key == "DOCUMENTATION" else "returns"] = {"_error": str(exc)}
    return out


def read_module_source(path: str | Path, limit: int = 200_000) -> Tuple[str, bool]:
    """Read the source (truncated by default); returns (source, truncated)."""
    p = Path(path).expanduser()
    try:
        text = p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return f"Read failed: {exc}", False
    if len(text) > limit:
        return text[:limit], True
    return text, False


# ---------------------------------------------------------------- discovery


def _default_interpreter(kind: str) -> str:
    """Interpreter to use when there is no shebang."""
    return sys.executable if kind == "python" else "/bin/sh"


#: A python shebang names a *language*, not a binary worth trusting: `/usr/bin/python3` is 3.6
#: on RHEL 7 and Ubuntu 18.04, 3.10 on 22.04, and `#!/usr/bin/env python3` resolves through the
#: child's PATH. Both are answered with the service's own interpreter instead.
_PY_SHEBANG = re.compile(r"^python(?:\d+(?:\.\d+)?)?$")


def _names_python(interpreter: str) -> bool:
    """Whether a shebang selects Python: ``/usr/bin/python3`` or ``/usr/bin/env python3 -u``."""
    parts = (interpreter or "").split()
    if not parts:
        return False
    prog = parts[0]
    if os.path.basename(prog) == "env" and len(parts) > 1:
        prog = parts[1]
    return bool(_PY_SHEBANG.match(os.path.basename(prog)))


def discover_modules(dirs: List[Path]) -> List[ModuleInfo]:
    """Scan module files in the directories (**subdirectories are not recursed**; the file name is
    the module name).

    - Skip files starting with ``_`` (reserved for shared code/templates) and hidden files
    - Same-named modules: the later one wins (directory order is priority)
    """
    out: List[ModuleInfo] = []
    index: Dict[str, int] = {}
    seen: set = set()
    for d in dirs:
        if not d.exists():
            continue
        try:
            entries = sorted(d.iterdir())
        except OSError:
            continue
        for p in entries:
            if not p.is_file() or p.suffix.lower() not in MODULE_SUFFIXES:
                continue
            if p.name.startswith("_"):
                continue
            rp = str(p.resolve())
            if rp in seen:
                continue
            seen.add(rp)
            try:
                info = parse_module_meta(p)
            except Exception as exc:  # one broken file must not take down the whole listing
                _log.warning("Failed to parse module %s: %s", p, exc)
                info = ModuleInfo(name=p.stem, path=rp, dir=str(d), syntax_ok=False,
                                  short_description=f"Parse failed: {exc}")
            if info.name in index:
                out[index[info.name]] = info
            else:
                index[info.name] = len(out)
                out.append(info)
    return out


def resolve_interpreter(info: ModuleInfo) -> str:
    """Which interpreter the module is actually run with.

    A Python module always runs on the service's own interpreter (`sys.executable`). The shebang
    says "run me with Python"; the path it names says nothing useful -- a distro python3 that
    predates 3.7 turns `from __future__ import annotations` into "future feature annotations is
    not defined", even though the service itself runs on 3.9+. The venv also carries the
    dependencies a module may import. This matches the ansible backend's
    `ansible_python_interpreter`, so a module behaves the same on both execution paths.

    A non-Python shebang (`/bin/sh`, `/usr/bin/perl`) is honoured as written.
    """
    if info.kind == "python" and (not info.interpreter or _names_python(info.interpreter)):
        return sys.executable
    return info.interpreter or _default_interpreter(info.kind)


# ---------------------------------------------------------------- service (with cache)


class ModuleService:
    """Module discovery service: caches by directory fingerprint, avoiding stat + parse on every
    request."""

    def __init__(self, settings: Optional[Settings] = None):
        self.settings = settings or get_settings()
        self._items: Optional[List[ModuleInfo]] = None
        self._sig = ""
        self._at = 0.0

    def _signature(self) -> str:
        parts: List[str] = []
        for d in self.settings.module_dirs:
            if not d.exists():
                continue
            try:
                entries = sorted(d.iterdir())
            except OSError:
                continue
            for p in entries:
                if not p.is_file() or p.suffix.lower() not in MODULE_SUFFIXES:
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                parts.append(f"{p.resolve()}|{st.st_mtime_ns}|{st.st_size}")
        return hashlib.sha1("\n".join(parts).encode("utf-8")).hexdigest()

    def _scan(self, refresh: bool = False) -> List[ModuleInfo]:
        sig = self._signature()
        fresh = self._items is not None and sig == self._sig
        if fresh and not refresh and (time.time() - self._at) < _CACHE_TTL:
            return self._items or []
        items = discover_modules(self.settings.module_dirs)
        self._items, self._sig, self._at = items, sig, time.time()
        return items

    def invalidate(self) -> None:
        self._items = None
        self._sig = ""
        self._at = 0.0

    def list(self, refresh: bool = False) -> List[ModuleInfo]:
        return sorted(self._scan(refresh=refresh), key=lambda m: m.name)

    def names(self, refresh: bool = False) -> List[str]:
        return [m.name for m in self.list(refresh=refresh)]

    def get(self, name: str, refresh: bool = False) -> Optional[ModuleInfo]:
        for m in self._scan(refresh=refresh):
            if m.name == name:
                return m
        return None

    def dicts(self, refresh: bool = False, root: Optional[Path] = None) -> List[Dict[str, Any]]:
        """Dict list for the API / UI (paths are relative to the project root by default, so
        absolute paths are not exposed)."""
        base = str(root or self.settings.root)
        out = []
        for m in self.list(refresh=refresh):
            d = m.model_dump()
            d["relative_path"] = _rel(m.path, base)
            d["executable"] = bool(resolve_interpreter(m))
            out.append(d)
        return out


def _rel(path: str, base: str) -> str:
    try:
        return str(Path(path).resolve().relative_to(Path(base).resolve()))
    except (ValueError, OSError):
        return path


# ---------------------------------------------------------------- module-level shortcuts
#
# engine / backend check "is this a custom module" on hot paths; going through the shared
# instance gives them the cache.

_service: ModuleService | None = None


def service(refresh: bool = False) -> ModuleService:
    """Shared instance for the is_custom/find hot paths.

    Rebuilt when the global settings object was swapped: a cached service keeps a reference to
    the settings it was created with, so after `set_settings()` (tests, reload) it would keep
    scanning the old directories and report "unknown module" for files that are right there.
    """
    global _service
    current = get_settings()
    if _service is None or _service.settings is not current:
        _service = ModuleService(current)
    elif refresh:
        _service.invalidate()
    return _service


def is_custom(name: str) -> bool:
    """Whether the module name is a custom module (cached for 10s, safe on hot paths)."""
    if not name:
        return False
    try:
        return name in service().names()
    except Exception as exc:  # an unreadable scan directory must not break scheduling
        _log.warning("Module scan failed: %s", exc)
        return False


def find(name: str) -> Optional[ModuleInfo]:
    """Find the file by module name; returns None when not found."""
    if not name:
        return None
    try:
        return service().get(name)
    except Exception as exc:
        _log.warning("Module scan failed: %s", exc)
        return None


def wants_context(name: str) -> bool:
    """Whether the module declares `x-clearflight-context: true` (wants the run context bundle)."""
    info = find(name)
    return bool(info and info.wants_context)


def module_dirs_env() -> str:
    """Join the directories into one `-M` value (separated by os.pathsep)."""
    return os.pathsep.join(str(d) for d in get_settings().module_dirs if d.exists())
