from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

from .process_args import executable_command, which_on_path, windows_system_binary


def _msix_version(path: Path) -> tuple[int, ...]:
    match = re.match(r"OpenAI\.Codex_(\d+(?:\.\d+)*)_", path.name, re.I)
    return tuple(map(int, match.group(1).split("."))) if match else ()


def _msix_codex() -> str | None:
    windows_apps = Path(r"C:\Program Files\WindowsApps")
    try:
        packages = [p for p in windows_apps.iterdir() if _msix_version(p)]
    except OSError:
        packages = []

    for package in sorted(packages, key=_msix_version, reverse=True):
        candidate = package / "app" / "resources" / "codex.exe"
        if _is_file(candidate):
            return str(candidate)

    try:
        result = subprocess.run(
            [windows_system_binary(r"WindowsPowerShell\v1.0\powershell.exe"), "-NoProfile", "-NonInteractive", "-Command",
             "[Console]::OutputEncoding = [Text.Encoding]::UTF8; "
             "Get-AppxPackage -Name '*Codex*' | Select-Object -ExpandProperty InstallLocation"],
            capture_output=True, encoding="utf-8-sig", errors="replace", timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None

    packages = [Path(line.strip()) for line in result.stdout.splitlines() if line.strip()]
    for package in sorted(packages, key=_msix_version, reverse=True):
        candidate = package / "app" / "resources" / "codex.exe"
        if package.is_absolute() and _msix_version(package) and _is_file(candidate):
            return str(candidate)
    return None


def _is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def locate_codex_binary(explicit_path: str | None = None) -> str:
    configured = explicit_path if explicit_path is not None else os.environ.get("CODEX_BIN")
    if configured is not None:
        candidate = Path(configured).expanduser()
        if _is_file(candidate):
            return str(candidate.absolute())
        option = "--codex-bin" if explicit_path is not None else "CODEX_BIN"
        raise FileNotFoundError(f"Codex CLI configured via {option} does not exist: {configured!r}. "
                                "Set --codex-bin to the installed Codex CLI executable.")

    on_windows = os.name == "nt"
    names = ("codex.exe", "codex.cmd", "codex.bat") if on_windows else ("codex",)
    found = which_on_path(names)
    if found:
        return found

    home = Path.home()
    candidates = []
    appdata = os.environ.get("APPDATA")
    if on_windows and appdata:
        candidates.extend(Path(appdata) / "npm" / name for name in ("codex.cmd", "codex.exe"))
    candidates.extend((home / ".npm-global/bin/codex",
                       home / ".cargo/bin" / ("codex.exe" if on_windows else "codex")))
    for candidate in candidates:
        if _is_file(candidate):
            return str(candidate)

    if on_windows:
        found = _msix_codex()
        if found:
            return found
    elif sys.platform == "darwin":
        candidate = Path("/Applications/Codex.app/Contents/Resources/codex")
        if _is_file(candidate):
            return str(candidate)

    raise FileNotFoundError("Codex CLI was not found. Install it with `npm install -g @openai/codex` "
                            "or provide its executable path with --codex-bin (or CODEX_BIN).")


def get_codex_version(codex_bin: str) -> str | None:
    try:
        result = subprocess.run(
            executable_command([codex_bin, "--version"]), stdin=subprocess.DEVNULL,
            capture_output=True, encoding="utf-8", errors="replace", timeout=10,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    return (result.stdout.strip() or None) if result.returncode == 0 else None
