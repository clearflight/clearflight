"""What this host can do, asked once.

ClearFlight is a Linux-first service: steps drop privileges with `setuid`, the run directory is
chowned, and `runuser` answers "can the step user execute this?" on the kernel's behalf. None of
that exists on Windows, which is a supported *trial* platform -- `start.bat` and `install.bat`
run the same code, with privilege drop off and the process's own identity used for steps.

The point of this module is that "no such attribute" never travels: `os.geteuid` is an
AttributeError on Windows, and a `try: import pwd` scattered through the engine turns a platform
difference into a stack trace in the middle of a run. Ask here instead.
"""
from __future__ import annotations

import os
import shutil
from typing import Optional, Union

IS_WINDOWS = os.name == "nt"
IS_POSIX = not IS_WINDOWS


def geteuid() -> int:
    """Effective user id, or -1 where the concept does not exist.

    -1 rather than 0 on purpose: 0 means root, and code that reads "am I root?" must answer
    *no* on Windows, not "yes, and therefore I can setuid".
    """
    getter = getattr(os, "geteuid", None)
    return getter() if getter is not None else -1


def is_root() -> bool:
    return geteuid() == 0


def can_demote() -> bool:
    """Whether this process could drop to another user at all."""
    return IS_POSIX and is_root()


def chown(path: "os.PathLike[str] | str", user: Optional[Union[str, int]] = None,
          group: Optional[Union[str, int]] = None) -> None:
    """Change ownership, or do nothing where the concept does not exist.

    `shutil.chown` is Unix-only and is not even an attribute on Windows, so a `try/except
    OSError` around it still raises AttributeError -- in the middle of starting a run, which
    reads as "the engine is broken" rather than "this platform has no uids".
    """
    if IS_WINDOWS:
        return
    shutil.chown(os.fspath(path), user=user, group=group)
