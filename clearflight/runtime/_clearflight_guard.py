"""In-process guard for Python steps: a Python audit hook that runs before every syscall wrapper.

Why an audit hook on top of namespaces and rlimits:

- The mount namespace makes `/usr`, `/etc`, the interpreter's `site-packages` read-only, so a
  script **cannot** rewrite the Python installation it runs on. That is the hard guarantee.
- The hook is the *early, readable* refusal: it turns "Read-only file system" (raised deep inside
  a library, after half the work is done) into "writing outside the workspace is not allowed by
  clearflight_python_script", and it also refuses process spawning and sockets when they are off.
- It is deliberately conservative about what it blocks. A guard that breaks `tempfile`,
  `multiprocessing` or `sqlite3` gets switched off in production, and then it protects nothing.

Known limit, stated rather than hidden: an audit hook is a Python-level control. Code that goes
straight to libc (`ctypes`) can bypass it — which is why `ctypes.dlopen` is refused unless
`allow_native: true`, and why the mount namespace, not this file, is the actual boundary.
"""
from __future__ import annotations

import contextlib
import os
import sys

#: Opening these for writing is harmless and common (`open(os.devnull, "w")`).
_DEVICE_ALLOW = frozenset({
    "/dev/null", "/dev/zero", "/dev/full", "/dev/random", "/dev/urandom",
    "/dev/stdout", "/dev/stderr", "/dev/stdin", "/dev/tty",
})

_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND

#: event -> ((path argument index, dir_fd argument index or None), ...)
#
# The dir_fd half is not decoration. `os.open("name", O_CREAT, dir_fd=fd)` creates the file
# inside *fd's* directory, and the cwd has nothing to do with it — resolving the relative path
# against the cwd let a script open a directory once and then write anywhere as root. The
# kernel already knows the answer, so we ask /proc instead of guessing.
_PATH_EVENTS = {
    "os.mkdir": ((0, 2),),
    "os.rmdir": ((0, 1),),
    "os.remove": ((0, 1),),
    "os.truncate": ((0, None),),
    "os.chmod": ((0, 2),),
    "os.chown": ((0, 3),),
    "os.utime": ((0, 3),),
    "os.rename": ((0, 2), (1, 3)),
    "os.link": ((0, 2), (1, 3)),
    "os.symlink": ((0, None), (1, 2)),
}

#: `os.fork` is a process spawn that never reaches `subprocess.Popen`; without it a script can
#: multiply itself past RLIMIT_NPROC's reach (and `--nproc` is a no-op for root anyway).
_SPAWN_EVENTS = frozenset({
    "subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn", "pty.spawn",
    "os.fork", "os.forkpty",
})

_NET_EVENTS = frozenset({
    "socket.connect", "socket.bind", "socket.getaddrinfo", "socket.sendto", "socket.sendmsg",
    "socket.sethostname",
})

_NATIVE_EVENTS = frozenset({
    "ctypes.dlopen", "ctypes.dlsym", "ctypes.dlsym/handle", "ctypes.call_function",
})


def _no_dir_fd(value) -> bool:
    """True when `value` means "no directory fd".

    The audit events for the path calls pass AT_FDCWD as -1, not None: `os.mkdir("x", 0o777)`
    arrives as `("x", 511, -1)`. Reading that as a real fd sent every plain mkdir to /proc and
    then denied it, so this distinction is load-bearing.
    """
    if value is None:
        return True
    return isinstance(value, int) and not isinstance(value, bool) and value < 0


#: (function, ((path parameter name, positional index, dir_fd keyword), ...))
#:
# The audit hook cannot cover `os.open`: CPython raises the "open" event with
# `(path, mode, flags)` and **no dir_fd** (verified on 3.11), so the one argument that decides
# where a relative path lands is invisible there. `os.open("id_rsa", O_CREAT, dir_fd=root_fd)`
# therefore passed the hook and wrote outside the workspace. Anything else that reaches the
# syscall through a directory fd has the same shape, so those calls are wrapped directly - the
# fd is keyword-only in every case, which is what makes this tractable.
#: The parameter names matter because a caller may pass the path by keyword
#: (`os.open(path="x", flags=..., dir_fd=fd)`) and a check that only read positional arguments
#: would be trivially sidestepped.
_DIRFD_CALLS = (
    ("open", (("path", 0, "dir_fd"),)),
    ("mkdir", (("path", 0, "dir_fd"),)),
    ("rmdir", (("path", 0, "dir_fd"),)),
    ("remove", (("path", 0, "dir_fd"),)),
    ("unlink", (("path", 0, "dir_fd"),)),
    ("rename", (("src", 0, "src_dir_fd"), ("dst", 1, "dst_dir_fd"))),
    ("link", (("src", 0, "src_dir_fd"), ("dst", 1, "dst_dir_fd"))),
    ("symlink", (("dst", 1, "dir_fd"),)),    # `src` is the link target, not a path we create
    ("chmod", (("path", 0, "dir_fd"),)),
    ("chown", (("path", 0, "dir_fd"),)),
    ("utime", (("path", 0, "dir_fd"),)),
)


class Guard:
    """Installed once, before user code, and never removable (`sys.addaudithook` is additive)."""

    def __init__(self, write_roots=None, allow_subprocess: bool = False,
                 allow_network: bool = False, allow_native: bool = False) -> None:
        roots = []
        for root in write_roots or ():
            try:
                roots.append(os.path.realpath(os.fspath(root)))
            except (TypeError, ValueError, OSError):
                continue
        self.roots = tuple(sorted(set(roots)))
        self.allow_subprocess = bool(allow_subprocess)
        self.allow_network = bool(allow_network)
        self.allow_native = bool(allow_native)
        self.denials = 0
        self._suspend = 0

    # ------------------------------------------------------------ policy helpers

    @contextlib.contextmanager
    def suspended(self):
        """Temporarily allow trusted runtime writes (the result file the launcher writes)."""
        self._suspend += 1
        try:
            yield
        finally:
            self._suspend -= 1

    def _absolute(self, path, dir_fd):
        """Absolute form of `path`, resolving `dir_fd` the way the kernel would.

        Returns None when the target cannot be pinned down (an int fd, a deleted directory, an
        unreadable /proc entry). Callers treat None as "refuse": a path we cannot resolve is a
        path we cannot vouch for.
        """
        if isinstance(path, int):
            return None
        try:
            value = os.fspath(path)
        except TypeError:
            return None
        if isinstance(value, bytes):
            try:
                value = value.decode(sys.getfilesystemencoding() or "utf-8", "surrogateescape")
            except Exception:
                return None
        if not isinstance(value, str):
            return None
        if os.path.isabs(value) or _no_dir_fd(dir_fd):
            return value
        if isinstance(dir_fd, bool):
            return None
        try:
            base = os.readlink("/proc/self/fd/%d" % int(dir_fd))
        except (OSError, ValueError, TypeError):
            return None
        # An fd whose directory was removed reads back as "<path> (deleted)"; joining onto that
        # would produce a path that resolves somewhere else entirely.
        if not os.path.isabs(base) or base.endswith(" (deleted)"):
            return None
        return os.path.join(base, value)

    def inside(self, path) -> bool:
        """True when `path` (after resolving symlinks) is under one of the writable roots."""
        value = self._absolute(path, None)
        if value is None:
            return False
        if value in _DEVICE_ALLOW:
            return True
        if not os.path.isabs(value):
            value = os.path.join(os.getcwd(), value)
        try:
            real = os.path.realpath(value)
        except OSError:
            return False
        for root in self.roots:
            if real == root or real.startswith(root + os.sep):
                return True
        return False

    def inside_at(self, path, dir_fd=None) -> bool:
        """`inside` for a call that may be relative to `dir_fd`."""
        if _no_dir_fd(dir_fd):
            return self.inside(path)
        value = self._absolute(path, dir_fd)
        if value is None:
            return False
        return self.inside(value)

    def _deny(self, action: str, detail: str) -> None:
        self.denials += 1
        raise PermissionError(
            f"clearflight_python_script: {action} is not allowed ({detail}). "
            "Writable roots: " + (", ".join(self.roots) or "none") +
            ". Write inside the workspace, or ask for the capability explicitly "
            "(allow_subprocess / allow_network / writable_paths).")

    # ------------------------------------------------------------ event handlers

    @staticmethod
    def _is_write(mode, flags) -> bool:
        if isinstance(mode, str):
            return any(c in mode for c in "wax+")
        if isinstance(flags, int):
            return bool(flags & _WRITE_FLAGS)
        return False

    def _on_open(self, args) -> None:
        if len(args) < 2:
            return
        path, mode = args[0], args[1]
        flags = args[2] if len(args) > 2 else None
        # CPython raises "open" with (path, mode, flags) only — no dir_fd — so this is None in
        # practice and `_DIRFD_CALLS["open"]` does the real work. Kept in case that changes.
        dir_fd = args[3] if len(args) > 3 else None
        if not self._is_write(mode, flags):
            return
        # Opening an already-open fd for writing (`open(fd)`) cannot be checked by path
        if isinstance(path, int):
            return
        if not self.inside_at(path, dir_fd):
            self._deny("writing a file", f"path={path!r} dir_fd={dir_fd!r}")

    def _on_path_event(self, event: str, args) -> None:
        for index, fd_index in _PATH_EVENTS[event]:
            if index >= len(args):
                continue
            path = args[index]
            if isinstance(path, int):
                continue
            dir_fd = args[fd_index] if fd_index is not None and fd_index < len(args) else None
            if not self.inside_at(path, dir_fd):
                self._deny(f"{event} outside the workspace",
                           f"path={path!r} dir_fd={dir_fd!r}")

    def hook(self, event: str, args) -> None:
        if self._suspend:
            return
        if event == "open":
            self._on_open(args)
        elif event in _PATH_EVENTS:
            self._on_path_event(event, args)
        elif event in _SPAWN_EVENTS and not self.allow_subprocess:
            self._deny("starting another process",
                       "set allow_subprocess: true on the step if the script needs it")
        elif event in _NET_EVENTS and not self.allow_network:
            self._deny("using the network",
                       "set allow_network: true on the step if the script needs it")
        elif event in _NATIVE_EVENTS and not self.allow_native:
            self._deny("loading native code through ctypes",
                       "set allow_native: true only for scripts you trust")

    # ------------------------------------------------------------ dir_fd wrappers

    def _wrap_dirfd(self, fn, pairs, is_open: bool = False):
        """Refuse `fn(...dir_fd=outside)` before the kernel resolves it.

        The hook cannot see this (see `_DIRFD_CALLS`), so the check moves to the call itself.
        Everything else stays the hook's job: this wrapper only answers "is the directory this
        fd points at inside a writable root?".
        """
        guard = self
        label = getattr(fn, "__name__", "call")

        def wrapper(*args, **kwargs):
            if not guard._suspend:
                for name, index, fd_name in pairs:
                    fd = kwargs.get(fd_name)
                    if _no_dir_fd(fd):
                        continue
                    path = kwargs.get(name)
                    if path is None:
                        if index >= len(args):
                            continue
                        path = args[index]
                    if isinstance(path, int):
                        continue
                    if is_open:
                        flags = args[1] if len(args) > 1 else kwargs.get("flags", 0)
                        if not guard._is_write(None, flags):
                            continue
                    if not guard.inside_at(path, fd):
                        guard._deny(f"{label} through a directory fd",
                                    f"path={path!r} {fd_name}={fd!r}")
            return fn(*args, **kwargs)

        wrapper.__name__ = label
        wrapper.__doc__ = getattr(fn, "__doc__", None)
        wrapper.__clearflight_guard__ = True
        return wrapper

    def _install_dirfd_wrappers(self) -> None:
        import posix

        done: dict = {}
        for module in (os, posix):
            for name, pairs in _DIRFD_CALLS:
                fn = getattr(module, name, None)
                if fn is None or getattr(fn, "__clearflight_guard__", False):
                    continue
                wrapped = done.get(id(fn))
                if wrapped is None:
                    wrapped = self._wrap_dirfd(fn, pairs, is_open=(name == "open"))
                    done[id(fn)] = wrapped
                setattr(module, name, wrapped)

    def _install_os_process_wrappers(self) -> None:
        """Refuse the direct `os` process APIs even when subprocesses are allowed.

        These functions bypass Python-level policy points (and `os.system`/`popen` hide a
        shell), so the only supported way to start a child process is `subprocess`, which
        remains governed by `allow_subprocess`. Wrapping both `os` and `posix` closes the
        aliases.
        """
        import posix

        prefixes = ("exec", "spawn", "fork", "posix_spawn")
        names = {"system", "popen"}
        done: dict = {}
        for module in (os, posix):
            for name in dir(module):
                if name not in names and not name.startswith(prefixes):
                    continue
                fn = getattr(module, name, None)
                if not callable(fn) or getattr(fn, "__clearflight_guard__", False):
                    continue
                wrapped = done.get(id(fn))
                if wrapped is None:
                    wrapped = self._wrap_os_process(module.__name__, name, fn)
                    done[id(fn)] = wrapped
                try:
                    setattr(module, name, wrapped)
                except (AttributeError, TypeError):  # pragma: no cover - read-only alias
                    pass

    def _wrap_os_process(self, module_name: str, name: str, fn):
        guard = self

        def wrapper(*args, **kwargs):
            if not guard._suspend:
                guard.denials += 1
                raise PermissionError(
                    f"clearflight_python_script: {module_name}.{name} is not allowed "
                    "(direct os process APIs are disabled; use subprocess when "
                    "allow_subprocess is true)")
            return fn(*args, **kwargs)

        wrapper.__name__ = name
        wrapper.__doc__ = getattr(fn, "__doc__", None)
        wrapper.__clearflight_guard__ = True
        return wrapper

    def install(self) -> None:
        sys.addaudithook(self.hook)
        self._install_dirfd_wrappers()
        self._install_os_process_wrappers()
