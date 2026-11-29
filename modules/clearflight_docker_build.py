#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""clearflight custom module: clearflight_docker_build

Builds a container image, optionally pushes it. Returns the image id / digest / tags
as a **value artifact** so downstream steps can use `{{ reg.image_id }}` directly:

    - name: build-image
      module: clearflight_docker_build
      args:
        context: .
        tags: ["registry.example.com/{{ app_name }}:{{ version }}"]
        build_args:
          APP_VERSION: "{{ version }}"
      register: img
    - name: deploy
      module: shell
      needs: [build-image]
      args:
        cmd: "kubectl set image deploy/app app={{ img.tags[0] }}"

Security conventions (following the two rules in `_template.py`):

- **The password never goes into argv**: registry login uses `--password-stdin`, so the
  password arrives on stdin and never shows up in `ps` / build logs / return values; the
  command in the logs is always masked.
- Value artifacts are emitted as plain keys (image_id / digest / tags / size), no files needed.

Why not `docker buildx build --load`: buildx is missing on some older daemons while
`docker build` exists everywhere. Pass the `platform` argument when multi-platform is needed.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

DOCUMENTATION = """
module: clearflight_docker_build
short_description: Build a Docker image (optionally push it) and return the image id and digest
description:
  - Builds an image with the docker CLI, supporting multiple tags, build-args,
    multi-stage target, platform and labels.
  - With push=true each tag is pushed; when username/password are given it logs in
    first (password via stdin, never in argv).
  - changed=true on a successful build (a build is itself an action, no "did the content change" check).
  - Pure local command execution, no docker SDK.
options:
  context:
    description: Build context directory (relative to the workspace or absolute)
    type: str
    default: "."
  dockerfile:
    description: Dockerfile path. Relative paths resolve against context; defaults to context/Dockerfile
    type: str
    default: "Dockerfile"
  image:
    description: A single image name (may carry a tag). Give at least one of image and tags; both are merged
    type: str
    default: ""
  tags:
    description: Image tag list, multiple allowed (same image tagged several times)
    type: list
    default: []
  build_args:
    description: Build arguments (--build-arg K=V)
    type: dict
    default: {}
  labels:
    description: Image label metadata (--label K=V)
    type: dict
    default: {}
  target:
    description: Target stage of a multi-stage build
    type: str
    default: ""
  platform:
    description: Target platform, e.g. linux/amd64, linux/arm64
    type: str
    default: ""
  network:
    description: Network mode during the build (host / none / default)
    type: str
    default: ""
  no_cache:
    description: Disable the build cache
    type: bool
    default: false
  pull:
    description: Pull the latest base image before building
    type: bool
    default: false
  docker:
    description: Path of the docker executable
    type: str
    default: docker
  push:
    description: Push all tags after the build
    type: bool
    default: false
  registry:
    description: Registry address to log in to (needed when pushing to a private registry)
    type: str
    default: ""
  username:
    description: Registry username; login happens only when password is given as well
    type: str
    default: ""
  password:
    description: Registry password (via stdin, never in argv / the return value)
    type: str
    default: ""
  extra_args:
    description: Raw extra arguments appended to docker build
    type: list
    default: []
  timeout:
    description: Timeout in seconds for a single docker command
    type: int
    default: 1800
author: clearflight
"""

EXAMPLES = """
# minimal usage: build one tag
- name: build
  module: clearflight_docker_build
  args:
    context: .
    tags: ["myapp:{{ version }}"]

# multiple tags + build args + multi-stage target
- name: build
  module: clearflight_docker_build
  args:
    context: .
    dockerfile: docker/Dockerfile
    tags:
      - "registry.example.com/team/myapp:{{ version }}"
      - "registry.example.com/team/myapp:latest"
    target: runtime
    platform: linux/amd64
    build_args:
      APP_VERSION: "{{ version }}"
      HTTP_PROXY: "{{ proxy }}"
    labels:
      org.opencontainers.image.revision: "{{ git_sha }}"

# build and push to a private registry (password comes from a credential, never logged)
- name: build-push
  module: clearflight_docker_build
  args:
    context: .
    tags: ["registry.example.com/team/myapp:{{ version }}"]
    push: true
    registry: registry.example.com
    username: "{{ registry_user }}"
    password: "{{ registry_password }}"
  register: img

# downstream pins the deployment to the digest (more reliable than a tag)
- name: deploy
  module: shell
  needs: [build-push]
  args:
    cmd: "kubectl set image deploy/app app={{ img.digest }}"
"""

RETURN = """
image_id:
  description: Image ID (sha256:...), read from docker image inspect after a successful build
  type: str
  returned: always
tags:
  description: Tags actually used by this build
  type: list
  returned: always
digest:
  description: Repo digest after pushing (empty when not pushed)
  type: str
  returned: always
size_bytes:
  description: Image size in bytes
  type: int
  returned: always
size_human:
  description: Human-readable size, e.g. 128.4 MB
  type: str
  returned: always
pushed:
  description: Whether a push was performed
  type: bool
  returned: always
build_seconds:
  description: Build duration in seconds, one decimal place
  type: float
  returned: always
cmd:
  description: The docker build command actually executed (password masked)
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
# Pure functions: tag normalization / command building / size formatting
# ---------------------------------------------------------------------------


def normalize_tags(image: str, tags: list) -> list:
    """Merge image and tags, de-duplicated and order-preserving.

    Returns an empty list when neither is given and lets the caller report it -- silently
    falling back to latest is the worst default: repeated builds overwrite each other and
    rollback cannot find the matching version.
    """
    out = []
    for raw in [image, *(tags or [])]:
        t = str(raw or "").strip()
        if t and t not in out:
            out.append(t)
    return out


def validate_tags(tags: list) -> str:
    """Return an error message; an empty string means OK."""
    if not tags:
        return "At least one image tag is required: image or tags"
    for t in tags:
        if any(ch.isspace() for ch in t):
            return f"Image tag must not contain whitespace: {t!r}"
        if t.startswith("-"):
            return f"Image tag must not start with '-': {t!r}"
        if ":" in t.rsplit("/", 1)[-1] and t.rsplit(":", 1)[-1] == "":
            return f"The tag part of the image reference must not be empty: {t!r}"
    return ""


def resolve_dockerfile(context: str, dockerfile: str) -> str:
    """Resolve a relative Dockerfile path against context.

        `-f` itself is relative to cwd, which is easy to get wrong.
        """
    df = str(dockerfile or "Dockerfile")
    if os.path.isabs(df):
        return df
    base = str(context or ".")
    return os.path.normpath(os.path.join(base, df))


def build_command(p: dict, tags: list) -> list:
    """Build the docker build command.

        The password plays no part: a build needs no login, login is a separate step.
        """
    cmd = [str(p.get("docker") or "docker"), "build"]
    cmd += ["-f", resolve_dockerfile(p.get("context") or ".", p.get("dockerfile") or "Dockerfile")]
    for tag in tags:
        cmd += ["-t", tag]
    for k, v in (p.get("build_args") or {}).items():
        cmd += ["--build-arg", f"{k}={v}"]
    for k, v in (p.get("labels") or {}).items():
        cmd += ["--label", f"{k}={v}"]
    if p.get("target"):
        cmd += ["--target", str(p["target"])]
    if p.get("platform"):
        cmd += ["--platform", str(p["platform"])]
    if p.get("network"):
        cmd += ["--network", str(p["network"])]
    if p.get("no_cache"):
        cmd.append("--no-cache")
    if p.get("pull"):
        cmd.append("--pull")
    for extra in (p.get("extra_args") or []):
        cmd.append(str(extra))
    cmd.append(str(p.get("context") or "."))
    return cmd


def login_command(p: dict) -> list:
    """docker login command: the password goes via stdin, argv only carries the username."""
    cmd = [str(p.get("docker") or "docker"), "login"]
    if p.get("registry"):
        cmd.append(str(p["registry"]))
    cmd += ["--username", str(p.get("username") or "")]
    cmd.append("--password-stdin")
    return cmd


def mask_command(cmd: list) -> str:
    """For logs: mask any fragment that could contain a password.

        With the current implementation argv has none.
        """
    out = []
    for c in cmd:
        text = str(c)
        if text.startswith("--password"):
            out.append("--password=***")
        else:
            out.append(text)
    return " ".join(out)


def human_size(num_bytes: int) -> str:
    size = float(num_bytes or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} GB"


def parse_inspect(text: str) -> str:
    """Trim the output of docker image inspect --format; return an empty string on failure."""
    return str(text or "").strip()


# ---------------------------------------------------------------------------
# Command execution
# ---------------------------------------------------------------------------


def _run(module, cmd: list, timeout: int, stdin_text: str = "") -> tuple:
    """Run a command and return (rc, stdout, stderr). Exceptions become (rc, '', msg)."""
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              input=stdin_text, timeout=max(1, int(timeout)))
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except FileNotFoundError:
        return 127, "", f"Command not found: {cmd[0]} (make sure docker is installed and on PATH)"
    except subprocess.TimeoutExpired:
        return 124, "", f"Command timed out (>{timeout}s): {cmd[0]}"
    except OSError as exc:
        return 126, "", f"Cannot execute {cmd[0]}: {exc}"


def _tail(text: str, lines: int = 6) -> str:
    parts = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    return " | ".join(parts[-lines:])[:600]


def _inspect(module, docker: str, tag: str, fmt: str, timeout: int) -> str:
    rc, out, _err = _run(module, [docker, "image", "inspect", tag, "--format", fmt], timeout)
    return parse_inspect(out) if rc == 0 else ""


# ---------------------------------------------------------------------------
# Main flow
# ---------------------------------------------------------------------------


def main() -> None:
    module = AnsibleModule(
        argument_spec={
            "context": {"type": "str", "default": "."},
            "dockerfile": {"type": "str", "default": "Dockerfile"},
            "image": {"type": "str", "default": ""},
            "tags": {"type": "list", "default": []},
            "build_args": {"type": "dict", "default": {}},
            "labels": {"type": "dict", "default": {}},
            "target": {"type": "str", "default": ""},
            "platform": {"type": "str", "default": ""},
            "network": {"type": "str", "default": ""},
            "no_cache": {"type": "bool", "default": False},
            "pull": {"type": "bool", "default": False},
            "docker": {"type": "str", "default": "docker"},
            "push": {"type": "bool", "default": False},
            "registry": {"type": "str", "default": ""},
            "username": {"type": "str", "default": ""},
            "password": {"type": "str", "default": ""},
            "extra_args": {"type": "list", "default": []},
            "timeout": {"type": "int", "default": 1800},
        },
        supports_check_mode=True,
    )
    p = module.params
    docker = str(p.get("docker") or "docker")
    tags = normalize_tags(p.get("image") or "", p.get("tags") or [])
    problem = validate_tags(tags)
    base = dict(changed=False, image_id="", tags=tags, digest="",
                size_bytes=0, size_human="", pushed=False, build_seconds=0.0)

    if problem:
        module.fail_json(msg=problem, cmd="", **base)

    cmd = build_command(p, tags)
    base["cmd"] = mask_command(cmd)

    if module.check_mode:
        module.exit_json(msg=f"[check] would run: {mask_command(cmd)}", **base)

    timeout = int(p.get("timeout") or 1800)

    # 1) Login (optional): password goes via stdin
    if p.get("push") and p.get("username") and p.get("password"):
        rc, out, err = _run(module, login_command(p), 120,
                            stdin_text=str(p["password"]) + "\n")
        if rc != 0:
            module.fail_json(
                msg=f"docker login failed (rc={rc}): {_tail(err or out)}",
                **base)
        # The login output may contain the username and registry but no password, safe to log
        if out.strip():
            print(out.strip(), file=sys.stderr)

    # 2) Build
    started = time.time()
    rc, out, err = _run(module, cmd, timeout)
    elapsed = round(time.time() - started, 1)

    # Build logs go to stderr: stdout carries only the final JSON, so tens of MB
    # of logs never pollute result parsing
    for chunk in (out, err):
        if chunk.strip():
            print(chunk.rstrip(), file=sys.stderr)

    base.update(changed=rc == 0, build_seconds=elapsed)
    if rc != 0:
        module.fail_json(
            msg=f"docker build failed (rc={rc}, {elapsed}s): {_tail(err or out)}", **base)

    # 3) Read image info (failure does not affect the successful build, those fields just stay empty)
    first = tags[0]
    image_id = _inspect(module, docker, first, "{{.Id}}", 60)
    size_raw = _inspect(module, docker, first, "{{.Size}}", 60)
    try:
        size_bytes = int(size_raw)
    except (TypeError, ValueError):
        size_bytes = 0
    base.update(image_id=image_id, size_bytes=size_bytes,
                size_human=human_size(size_bytes))

    # 4) Push
    pushed = 0
    digest = ""
    if p.get("push"):
        for tag in tags:
            prc, pout, perr = _run(module, [docker, "push", tag], timeout)
            if pout.strip() or perr.strip():
                print((pout + perr).strip(), file=sys.stderr)
            if prc != 0:
                base["pushed"] = True
                module.fail_json(
                    msg=f"docker push failed: {tag} (rc={prc}): {_tail(perr or pout)}",
                    **base)
            pushed += 1
        digest = _inspect(module, docker, first, "{{index .RepoDigests 0}}", 60)

    base.update(pushed=bool(pushed), digest=digest)
    module.exit_json(
        msg=(f"Image built: {', '.join(tags)} ({base['size_human']}, {elapsed}s"
             + (", pushed" if pushed else "") + ")"),
        **base)


if __name__ == "__main__":
    main()
