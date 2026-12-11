"""Locate a real POSIX bash (Git Bash) on Windows.

Bare ``bash`` on a Windows CI runner resolves to
C:\\Windows\\System32\\bash.exe (the WSL launcher) because System32 precedes
Git's bin in PATH and the pytest step runs under PowerShell. The WSL launcher
exits 1 with a UTF-16 message when no distro is installed, so Linux-only
guard scripts must be run under Git Bash instead. This helper finds Git Bash
explicitly and proves it answers ``uname -s`` with a MINGW/CYGWIN/MSYS
string; it returns None when no usable POSIX bash exists (callers skip).
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path


def msys_path(path) -> str:
    """Convert a Windows path to the MSYS form Git Bash understands.

    A ``C:\\...`` entry in PATH is mangled by bash's ``:`` split (the drive
    letter becomes its own entry), so fake helper dirs must be passed as
    ``/c/...`` for Git Bash to find them.
    """
    text = str(path)
    if os.name == "nt" and len(text) >= 2 and text[1] == ":":
        return "/" + text[0].lower() + "/" + text[2:].replace("\\", "/").lstrip("/")
    return text.replace("\\", "/") if os.name == "nt" else text


def find_posix_bash() -> str | None:
    """Return a bash whose ``uname -s`` reports a POSIX-like host, else None."""
    if os.name != "nt":
        return "bash"
    candidates: list[str] = []
    for base in (os.environ.get("ProgramFiles", r"C:\Program Files"),
                 os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")):
        candidates.append(str(Path(base) / "Git" / "bin" / "bash.exe"))
        candidates.append(str(Path(base) / "Git" / "usr" / "bin" / "bash.exe"))
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry:
            continue
        candidate = Path(entry) / "bash.exe"
        if candidate.is_file():
            candidates.append(str(candidate))
    seen: set[str] = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        # Never the WSL launcher: it exits 1 with a UTF-16 message when no
        # distro is installed and cannot run the guard scripts at all.
        if "system32" in candidate.lower():
            continue
        try:
            proc = subprocess.run(
                [candidate, "-c", "uname -s"],
                capture_output=True, text=True, timeout=15)
        except Exception:
            continue
        if proc.returncode == 0 and any(
                token in proc.stdout for token in ("MINGW", "CYGWIN", "MSYS")):
            return candidate
    return None
