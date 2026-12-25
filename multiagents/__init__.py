"""Delegate coding and review tasks to command-line agents."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path


class Problem(Exception):
    """An expected failure, shown to the user without a traceback."""


def executable(program: str) -> str:
    # Windows, and a PATH with ".", also search the current folder, where a repository could plant a program.
    path = shutil.which(program)
    return path if path and Path(path).is_absolute() else ""


def run(program: str, *arguments: str, folder: Path | None = None, stdin: str = "") -> subprocess.CompletedProcess[str]:
    path = executable(program)
    if not path:
        raise Problem(f"Install {program} and add its directory to PATH.")
    try:
        return subprocess.run([path, *arguments], cwd=folder, input=stdin, capture_output=True,
                              encoding="utf-8", errors="replace")
    except OSError as error:
        raise Problem(f"Cannot run {program}: {error}") from error
