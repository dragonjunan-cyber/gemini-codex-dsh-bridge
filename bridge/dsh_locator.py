from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from .process_args import executable_command, which_on_path


def _is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _windows_registry_dsh() -> list[Path]:
    if os.name != "nt":
        return []
    try:
        import winreg
    except ImportError:
        return []
    found: list[Path] = []
    subkey_path = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(root, subkey_path) as parent:
                index = 0
                while True:
                    try:
                        name = winreg.EnumKey(parent, index)
                    except OSError:
                        break
                    index += 1
                    try:
                        with winreg.OpenKey(parent, name) as entry:
                            display, _ = winreg.QueryValueEx(entry, "DisplayName")
                            if not isinstance(display, str) or "deepseek harness" not in display.lower():
                                continue
                            location = ""
                            try:
                                location, _ = winreg.QueryValueEx(entry, "InstallLocation")
                            except OSError:
                                pass
                            if not location:
                                try:
                                    uninstall, _ = winreg.QueryValueEx(entry, "UninstallString")
                                    if isinstance(uninstall, str) and uninstall.strip():
                                        raw = uninstall.strip()
                                        if raw.startswith('"'):
                                            raw = raw[1:].split('"', 1)[0]
                                        else:
                                            raw = raw.split(None, 1)[0]
                                        location = str(Path(raw).parent)
                                except OSError:
                                    pass
                            if isinstance(location, str) and location.strip():
                                base = Path(location.strip().strip('"'))
                                found.append(base / "resources" / "runtime" / "cli" / "bin" / "dsh.cmd")
                    except OSError:
                        continue
        except OSError:
            continue
    return found


def locate_dsh_binary(explicit_path: str | None = None) -> str:
    configured = explicit_path if explicit_path is not None else os.environ.get("DSH_BIN")
    if configured is not None:
        candidate = Path(configured).expanduser()
        if _is_file(candidate):
            return str(candidate.absolute())
        option = "--dsh-bin" if explicit_path is not None else "DSH_BIN"
        raise FileNotFoundError(
            f"DeepSeek Harness CLI configured via {option} does not exist: {configured!r}. "
            "Set --dsh-bin to the installed DeepSeek Harness (`dsh`) executable."
        )

    on_windows = os.name == "nt"
    names = ("dsh.exe", "dsh.cmd", "dsh.bat") if on_windows else ("dsh",)
    found = which_on_path(names)
    if found:
        return found

    home = Path.home()
    candidates: list[Path] = []
    if on_windows:
        appdata = os.environ.get("APPDATA")
        localappdata = os.environ.get("LOCALAPPDATA")
        if appdata:
            candidates.extend(Path(appdata) / "npm" / name for name in ("dsh.cmd", "dsh.exe"))
        if localappdata:
            candidates.append(Path(localappdata) / "pnpm" / "dsh.cmd")
            candidates.append(
                Path(localappdata) / "Programs" / "DeepSeek Harness" / "resources" / "runtime" / "cli" / "bin" / "dsh.cmd"
            )
        candidates.extend(_windows_registry_dsh())
        for root in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
            if root:
                candidates.append(Path(root) / "DeepSeek Harness" / "resources" / "runtime" / "cli" / "bin" / "dsh.cmd")
    else:
        candidates.extend((
            home / ".npm-global" / "bin" / "dsh",
            home / ".local" / "share" / "pnpm" / "dsh",
            home / ".local" / "bin" / "dsh",
        ))
        if sys.platform == "darwin":
            candidates.append(Path("/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh"))

    for candidate in candidates:
        if _is_file(candidate):
            return str(candidate.absolute())

    raise FileNotFoundError(
        "DeepSeek Harness CLI (`dsh`) was not found. Install DeepSeek Harness Desktop or "
        "`npm install -g @deepseek-ai/dsh`, or provide its path with --dsh-bin (or DSH_BIN)."
    )


def resolve_dsh_invocation(dsh_bin: str) -> tuple[list[str], dict[str, str]]:
    """Return direct argv prefix and extra env for invoking dsh without .cmd batch quoting hazards."""
    path = Path(dsh_bin)
    if os.name == "nt" and path.suffix.lower() in (".cmd", ".bat"):
        # Standard DeepSeek Harness Desktop layout:
        # <install>\resources\runtime\cli\bin\dsh.cmd -> <install>\DeepSeek Harness.exe
        try:
            install_root = path.resolve().parents[4]
            electron_exe = install_root / "DeepSeek Harness.exe"
            cli_js = (
                install_root / "resources" / "app.asar" / "dsh" / "node_modules"
                / "@deepseek-ai" / "dsh-desktop-host" / "lib" / "cli.js"
            )
            if _is_file(electron_exe) and (install_root / "resources" / "app.asar").is_file():
                return [str(electron_exe), "--expose-internals", str(cli_js)], {"ELECTRON_RUN_AS_NODE": "1"}
        except (IndexError, OSError):
            pass
    return [dsh_bin], {}


def resolve_dsh_node(dsh_bin: str | None = None) -> tuple[list[str], dict[str, str]] | None:
    """Locate a Node 24+ runtime (preferring DeepSeek Harness's bundled Electron Node) for zstd decoding."""
    if dsh_bin:
        prefix, extra_env = resolve_dsh_invocation(dsh_bin)
        if extra_env.get("ELECTRON_RUN_AS_NODE") == "1" and prefix:
            return [prefix[0]], {"ELECTRON_RUN_AS_NODE": "1"}
    node = which_on_path(("node.exe", "node") if os.name == "nt" else ("node",))
    if node:
        return [node], {}
    return None


def get_dsh_version(dsh_bin: str) -> str | None:
    prefix, extra_env = resolve_dsh_invocation(dsh_bin)
    env = os.environ.copy()
    env.update(extra_env)
    try:
        result = subprocess.run(
            executable_command([*prefix, "--version"]),
            stdin=subprocess.DEVNULL, capture_output=True,
            encoding="utf-8", errors="replace", timeout=15, env=env,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    return lines[-1] if lines else None
