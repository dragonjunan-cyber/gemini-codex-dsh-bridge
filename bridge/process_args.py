from __future__ import annotations

import os
import shutil
import subprocess


def which_on_path(names: tuple[str, ...], *excluded_dirs: str) -> str | None:
    """Resolve from absolute PATH entries without the Windows cwd search."""
    excluded = {os.path.normcase(os.path.realpath(path)) for path in (os.getcwd(), *excluded_dirs)}
    for entry in os.get_exec_path():
        directory = entry.strip('"') if os.name == "nt" else entry
        if not os.path.isabs(directory):
            continue
        if os.path.normcase(os.path.realpath(directory)) in excluded:
            continue
        for name in names:
            candidate = os.path.join(directory, name)
            # A fully qualified name bypasses shutil.which's Windows cwd lookup.
            found = shutil.which(candidate)
            if found:
                return found
    return None


def windows_system_binary(relative_path: str) -> str:
    return os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", relative_path)


def executable_command(arguments: list[str]) -> list[str] | str:
    """Return argv, or a quoted cmd.exe command line for a Windows batch shim."""
    if os.name != "nt" or not arguments[0].lower().endswith((".cmd", ".bat")):
        return arguments

    cmd = windows_system_binary("cmd.exe")
    quoted = []
    for argument in arguments:
        if any(character in argument for character in '%"\r\n\0'):
            raise ValueError("A Windows Codex batch shim cannot safely receive %, quotes, or line breaks in arguments. "
                             "Use the Codex .exe via --codex-bin for these values.")
        # Quote each argument before cmd parses it. Double trailing backslashes
        # for the native program that the shim launches with %*.
        trailing_slashes = len(argument) - len(argument.rstrip("\\"))
        quoted.append('"' + argument + "\\" * trailing_slashes + '"')
    return subprocess.list2cmdline([cmd]) + ' /d /v:off /s /c "' + " ".join(quoted) + '"'
