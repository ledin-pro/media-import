from __future__ import annotations

import os
import platform
import subprocess
from collections.abc import Sequence
from typing import Any


def is_windows() -> bool:
    return os.name == "nt"


def hidden_window_kwargs() -> dict[str, Any]:
    """Return subprocess kwargs that suppress console windows on Windows.

    A Python CLI started from Explorer or a GUI host has no console; every
    `subprocess.run` for ffmpeg, qpdf, soffice, or `ocr` would otherwise flash a
    black window. The flag is not defined off Windows, so callers always merge
    the returned mapping into their kwargs.
    """

    if not is_windows():
        return {}
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return {"creationflags": creationflags} if creationflags else {}


def run_quiet(
    command: Sequence[str],
    *,
    timeout: float | None = None,
    check: bool = False,
    text: bool = True,
    env: dict[str, str] | None = None,
    capture_output: bool = True,
) -> Any:
    """Run a subprocess without a console window and without shell parsing.

    Command arguments are always passed as a sequence so paths containing
    spaces or non-ASCII characters never depend on shell quoting rules, which
    differ between POSIX shells and `cmd.exe`.
    """

    return subprocess.run(
        list(command),
        capture_output=capture_output,
        check=check,
        text=text,
        timeout=timeout,
        env=env,
        **hidden_window_kwargs(),
    )


def platform_label() -> str:
    system = platform.system() or os.name
    machine = platform.machine() or "unknown"
    return f"{system}-{machine}".casefold()
