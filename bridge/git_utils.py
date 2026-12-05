from __future__ import annotations

import os
import subprocess
import threading

from .process_args import which_on_path

MAX_METADATA_CHARS = 50_000
GIT_TIMEOUT = 5


def _read_git(cwd: str, *args: str, limit: int) -> tuple[str, bool]:
    cwd = os.path.abspath(cwd)
    git_bin = which_on_path(("git.exe",) if os.name == "nt" else ("git",), cwd)
    if not git_bin:
        return "", False
    byte_limit = max(0, limit) * 4
    try:
        proc = subprocess.Popen(
            [git_bin, "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null",
             "--no-optional-locks", "-C", cwd, *args],
            cwd=os.path.dirname(git_bin),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
    except OSError:
        return "", False

    captured = []

    def read() -> None:
        try:
            with proc.stdout as pipe:
                captured.append(pipe.read(byte_limit + 1))
        finally:
            if captured and len(captured[0]) > byte_limit and proc.poll() is None:
                proc.kill()

    # A separate reader keeps the timeout effective on Windows pipes as well
    # as Unix, including when Git has not produced any output yet.
    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    try:
        proc.wait(timeout=GIT_TIMEOUT)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        return "", False
    reader.join(timeout=GIT_TIMEOUT)
    if not captured:
        return "", False
    data = captured[0]
    capped = len(data) > byte_limit
    if proc.returncode != 0 and not capped:
        return "", False
    value = data.decode("utf-8", errors="replace")
    return value[:limit], capped or len(value) > limit


def _git(cwd: str, *args: str) -> str:
    return _read_git(cwd, *args, limit=MAX_METADATA_CHARS)[0]


def is_git_repo(cwd: str) -> bool:
    return (_git(cwd, "rev-parse", "--is-inside-work-tree") or "").strip() == "true"


def get_git_branch(cwd: str) -> str | None:
    return (_git(cwd, "symbolic-ref", "--quiet", "--short", "HEAD") or "").strip() or None


def get_git_context(cwd: str | None) -> dict:
    repo = bool(cwd and is_git_repo(cwd))
    status, truncated = _read_git(cwd, "status", "--short", "--no-renames", "--untracked-files=all", "--", ".",
                                  limit=5000) if repo else ("", False)
    return {"is_git_repo": repo, "branch": get_git_branch(cwd) if repo else None,
            "status_short": status.rstrip("\n") + ("\n[git status truncated]" if truncated else "")}


def _diff(cwd: str, *flags: str, limit: int) -> tuple[str, bool]:
    args = ("diff", "--no-color", "--no-ext-diff", "--no-textconv", "--no-renames", "--relative", *flags)
    staged, staged_capped = _read_git(cwd, *args, "--cached", "--", ".", limit=limit)
    unstaged, unstaged_capped = _read_git(cwd, *args, "--", ".", limit=limit)
    staged, unstaged = staged.rstrip("\n"), unstaged.rstrip("\n")
    diff = f"[Staged]\n{staged}\n\n[Unstaged]\n{unstaged}" if staged and unstaged else staged or unstaged
    return _truncate_diff(diff, limit, staged_capped or unstaged_capped)


def _untracked(cwd: str) -> list[str]:
    output = _git(cwd, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all", "--", ".")
    return [entry[3:] for entry in output.split("\0")[:-1] if entry.startswith("?? ")]


def _truncate_diff(diff: str, limit: int, capped: bool) -> tuple[str, bool]:
    limit = max(0, limit)
    if len(diff) <= limit and not capped:
        return diff, False
    marker = "[diff truncated]"
    if limit <= len(marker):
        return marker[:limit], True
    preview = diff[:limit - len(marker) - 1]
    if "\n" in preview:
        preview = preview.rsplit("\n", 1)[0]
    return f"{preview}\n{marker}", True


def _status(cwd: str) -> dict:
    result = {
        "is_git_repo": is_git_repo(cwd), "branch": None, "status_short": "",
        "diff_stat": "", "untracked_files": [],
    }
    if result["is_git_repo"]:
        result["branch"] = get_git_branch(cwd)
        status, capped = _read_git(
            cwd, "status", "--short", "--no-renames", "--untracked-files=all", "--", ".", limit=MAX_METADATA_CHARS,
        )
        result["status_short"] = status.rstrip("\n") + ("\n[git status truncated]" if capped else "")
        result["diff_stat"] = _diff(cwd, "--stat", limit=MAX_METADATA_CHARS)[0]
        result["untracked_files"] = _untracked(cwd)
    return result


def _collect(cwd: str, max_chars: int, diff_key: str) -> dict:
    result = _status(cwd)
    result[diff_key], result["diff_truncated"] = _diff(cwd, limit=max(0, max_chars)) if result["is_git_repo"] else ("", False)
    return result


def collect_git_changes(cwd: str, max_diff_chars: int = 2500) -> dict:
    return _collect(cwd, max_diff_chars, "diff_preview")


def get_full_diff(cwd: str, max_chars: int = 50000) -> dict:
    return _collect(cwd, max_chars, "diff")


def capture_git_snapshot(cwd: str) -> dict:
    changes = _status(cwd)
    if changes["is_git_repo"]:
        changes["head"] = (_git(cwd, "rev-parse", "--verify", "HEAD") or "").strip() or None
        changes["diff_preview"], changes["diff_truncated"] = _diff(cwd, limit=2500)
    return changes
