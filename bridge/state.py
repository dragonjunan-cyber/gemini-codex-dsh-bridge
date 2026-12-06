from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from .codex_runner import SANDBOX_LEVELS, CodexRunner, RunResult, valid_thread_id
from . import codex_sessions
from .dsh_runner import DshRunner
from . import dsh_sessions
from .git_utils import capture_git_snapshot, collect_git_changes, get_git_branch, is_git_repo
from .receipt import MIN_RECEIPT_CHARS, format_receipt
from .workspace_snapshot import (
    build_task_artifacts,
    capture_multi_snapshot,
    diff_workspace_snapshots,
    extract_target_dirs_from_text,
    read_requested_files,
)

BACKENDS = ("codex", "dsh")


LOGGER = logging.getLogger(__name__)
MAX_TASK_LOG_BYTES = 256 * 1024
MAX_LIVE_LOG_BYTES = 32 * 1024


class BusyError(Exception):
    pass


class SandboxError(ValueError):
    pass


class PickerUnavailableError(RuntimeError):
    pass


def pick_workspace_directory(initial_dir: str | None = None, *, timeout: float = 120.0) -> str | None:
    script = (
        "import json, os, sys, tkinter as tk\n"
        "from tkinter import filedialog\n"
        "initial = os.environ.get('GCB_PICK_INITIAL') or ''\n"
        "root = tk.Tk()\n"
        "root.withdraw()\n"
        "try:\n"
        "    root.attributes('-topmost', True)\n"
        "except Exception:\n"
        "    pass\n"
        "root.update()\n"
        "kwargs = {'title': 'Select workspace folder for Codex', 'mustexist': True}\n"
        "if initial and os.path.isdir(initial):\n"
        "    kwargs['initialdir'] = initial\n"
        "selected = filedialog.askdirectory(**kwargs)\n"
        "root.destroy()\n"
        "print(json.dumps({'cwd': selected or None}))\n"
    )
    env = os.environ.copy()
    if initial_dir and isinstance(initial_dir, str) and "\0" not in initial_dir:
        expanded = os.path.abspath(os.path.expanduser(initial_dir))
        if os.path.isdir(expanded):
            env["GCB_PICK_INITIAL"] = expanded
    try:
        completed = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise PickerUnavailableError("Folder picker timed out.") from exc
    except OSError as exc:
        raise PickerUnavailableError("Native folder picker is unavailable on this system.") from exc
    if completed.returncode != 0:
        raise PickerUnavailableError("Native folder picker is unavailable on this system. Enter a path or choose a recent workspace.")
    lines = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
    if not lines:
        return None
    try:
        data = json.loads(lines[-1])
    except ValueError as exc:
        raise PickerUnavailableError("Folder picker returned an invalid response.") from exc
    chosen = data.get("cwd") if isinstance(data, dict) else None
    return os.path.abspath(chosen) if isinstance(chosen, str) and chosen.strip() else None


def _state_path(cwd: str) -> Path:
    workspace = os.path.abspath(cwd)
    digest = hashlib.sha256(os.fsencode(workspace)).hexdigest()[:16]
    path = Path.home() / ".gemini-codex-bridge" / f"state-{digest}.json"
    if path.resolve().is_relative_to(Path(workspace).resolve()):
        raise ValueError("Persistent state must be outside the Bridge workspace. Use a narrower --cwd.")
    return path


def _json_size(value) -> int:
    # With ensure_ascii, every character in the compact JSON is one wire byte.
    return len(json.dumps(value, ensure_ascii=True, separators=(",", ":")))


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _check_receipt_limit(limit: int) -> None:
    if type(limit) is not int or limit < MIN_RECEIPT_CHARS:
        raise ValueError(f"max_receipt_chars must be an integer of at least {MIN_RECEIPT_CHARS}")


class BridgeState:
    def __init__(self, cwd: str | None, codex_bin: str | None, codex_version: str | None = None,
                 sandbox: str = "danger-full-access", model: str | None = None, effort: str | None = None,
                 timeout_seconds: float = 1200, max_receipt_chars: int = 6000, token: str = "",
                 persist_state: bool = False, runner_factory=None, *, codex_home=None, cwd_locked: bool | None = None,
                 backend: str = "codex", dsh_bin: str | None = None, dsh_version: str | None = None,
                 dsh_home=None, dsh_runner_factory=None):
        _check_receipt_limit(max_receipt_chars)
        if sandbox not in SANDBOX_LEVELS:
            raise SandboxError(f"Unknown Bridge sandbox: {sandbox!r}")
        if backend not in BACKENDS:
            raise ValueError(f"Unknown Bridge backend: {backend!r}")
        self.cwd = os.path.abspath(codex_sessions.clean_cwd(cwd)) if cwd else None
        self.cwd_locked = bool(self.cwd) if cwd_locked is None else cwd_locked
        self.backend = backend
        self.codex_home = str(codex_sessions.resolve_codex_home(codex_home))
        self.dsh_home = str(dsh_sessions.resolve_dsh_home(dsh_home))
        self.active_session: dict | None = None
        self.binding_id = uuid.uuid4().hex
        self.codex_bin = codex_bin
        self.codex_version = codex_version
        self.dsh_bin = dsh_bin
        self.dsh_version = dsh_version
        self.sandbox = sandbox
        self.model = model
        self.effort = effort
        self.timeout_seconds = timeout_seconds
        self.max_receipt_chars = max_receipt_chars
        self.token = token
        self.thread_id: str | None = None
        self.thread_sandbox: str | None = None
        self.current_task: dict | None = None
        self.history: deque[dict] = deque(maxlen=50)
        self._persist_state = persist_state
        self._path = _state_path(self.cwd) if persist_state and self.cwd else None
        self.last_files_dir: str | None = None
        self._runner_factory = runner_factory or CodexRunner
        self._dsh_runner_factory = dsh_runner_factory or DshRunner
        self._runner: CodexRunner | DshRunner | None = None
        self._worker: threading.Thread | None = None
        self._lock = threading.RLock()
        self._subscribers: set[queue.Queue] = set()
        self._closing = False
        self._load()

    def _load(self, *, restore_thread=True) -> None:
        if self._path is None:
            return
        try:
            state = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(state, dict) or not isinstance(state.get("history"), list):
                raise ValueError("invalid state format")
            thread_id = state.get("thread_id")
            sandbox = state.get("thread_sandbox")
            if restore_thread and valid_thread_id(thread_id) and isinstance(sandbox, str) and sandbox in SANDBOX_LEVELS:
                self.thread_id = thread_id
                self.thread_sandbox = sandbox
            if restore_thread and valid_thread_id(thread_id) and state.get("active_session_id") == thread_id:
                try:
                    session = codex_sessions.get_codex_session(thread_id, self.codex_home)
                except (FileNotFoundError, ValueError):
                    session = None
                if session and session["id"] == thread_id and session["cwd_exists"] and \
                        codex_sessions.canonical_cwd(session["cwd"]) == codex_sessions.canonical_cwd(self.cwd):
                    self.thread_id = thread_id
                    self.thread_sandbox = codex_sessions.session_sandbox(session["sandbox_policy"])
                    self.active_session = self._session_view(session)
            self.history.extend(task for task in state["history"][:50]
                                if isinstance(task, dict) and isinstance(task.get("task_id"), str))
        except FileNotFoundError:
            pass
        except (OSError, ValueError, RecursionError) as exc:
            LOGGER.warning("Could not read Bridge state: %s", exc)

    def _save(self) -> None:
        if self._path is None:
            return
        temporary_path = None
        try:
            self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self._path.parent,
                                             prefix=self._path.stem + "-", suffix=".tmp", delete=False) as handle:
                temporary_path = handle.name
                saved_history = [{k: v for k, v in item.items() if k != "artifacts"} for item in self.history]
                json.dump({"thread_id": self.thread_id, "thread_sandbox": self.thread_sandbox,
                           "active_session_id": self.active_session["id"] if self.active_session else None,
                           "history": saved_history}, handle, ensure_ascii=True)
            os.replace(temporary_path, self._path)
            temporary_path = None
        except OSError as exc:
            LOGGER.warning("Could not save Bridge state: %s", exc)
        finally:
            if temporary_path is not None:
                try:
                    Path(temporary_path).unlink(missing_ok=True)
                except OSError as exc:
                    LOGGER.warning("Could not remove temporary Bridge state: %s", exc)

    @staticmethod
    def _disconnect(subscriber: queue.Queue) -> None:
        while True:
            try:
                subscriber.get_nowait()
            except queue.Empty:
                break
        subscriber.put_nowait(None)

    def subscribe(self) -> queue.Queue:
        subscriber = queue.Queue(maxsize=256)
        with self._lock:
            if self._closing:
                subscriber.put_nowait(None)
            else:
                self._subscribers.add(subscriber)
        return subscriber

    def subscribe_snapshot(self) -> tuple[queue.Queue, dict]:
        with self._lock:
            return self.subscribe(), self.info()

    def unsubscribe(self, subscriber: queue.Queue) -> None:
        with self._lock:
            self._subscribers.discard(subscriber)

    def publish(self, event_type: str, data: dict) -> None:
        with self._lock:
            for subscriber in tuple(self._subscribers):
                try:
                    subscriber.put_nowait((event_type, data))
                except queue.Full:
                    self._subscribers.remove(subscriber)
                    self._disconnect(subscriber)

    @staticmethod
    def _task_overview(task: dict | None, include_receipt: bool = False) -> dict | None:
        if task is None:
            return None
        detail_fields = {"logs", "git_before", "git_after", "git_changes", "stderr", "artifacts"}
        if not include_receipt:
            detail_fields.add("receipt")
        overview = copy.deepcopy({key: value for key, value in task.items() if key not in detail_fields})
        prompt = overview.get("prompt")
        if isinstance(prompt, str) and len(prompt) > 4000:
            overview["prompt"] = prompt[:4000] + "\n[prompt truncated]"
        return overview

    @property
    def busy(self) -> bool:
        with self._lock:
            return self.current_task is not None

    def default_workspace(self) -> str:
        with self._lock:
            cwd, locked, backend = self.cwd, self.cwd_locked, self.backend
        if cwd and os.path.isdir(cwd):
            return cwd
        if not locked:
            if backend == "dsh":
                recent = dsh_sessions.list_recent_dsh_workspaces(self.dsh_home, limit=1, dsh_bin=self.dsh_bin)
            else:
                recent = codex_sessions.list_recent_workspaces(self.codex_home, limit=1)
            if recent and os.path.isdir(recent[0]["cwd"]):
                return recent[0]["cwd"]
        return str(Path.home().resolve())

    def backends_info(self) -> dict:
        return {
            "codex": {"available": bool(self.codex_bin), "version": self.codex_version,
                      "bin": self.codex_bin, "label": "Codex"},
            "dsh": {"available": bool(self.dsh_bin), "version": self.dsh_version,
                    "bin": self.dsh_bin, "label": "DeepSeek Harness"},
        }

    def info(self) -> dict:
        with self._lock:
            return {
                "cwd": self.cwd, "default_cwd": self.default_workspace(),
                "backend": self.backend, "backends": self.backends_info(),
                "codex_bin": self.codex_bin, "codex_version": self.codex_version,
                "dsh_bin": self.dsh_bin, "dsh_version": self.dsh_version,
                "cwd_locked": self.cwd_locked, "codex_home": self.codex_home, "dsh_home": self.dsh_home,
                "binding_id": self.binding_id,
                "active_session": copy.deepcopy(self.active_session),
                "thread_id": self.thread_id, "thread_sandbox": self.thread_sandbox,
                "busy": self.current_task is not None,
                "current_task": self._task_overview(self.current_task),
                "defaults": {"sandbox": self.sandbox, "model": self.model, "effort": self.effort,
                             "timeout_seconds": self.timeout_seconds, "max_receipt_chars": self.max_receipt_chars},
            }

    def select_backend(self, backend: str) -> dict:
        with self._lock:
            if self.current_task is not None or self._closing:
                raise BusyError("Cannot switch backends while a task is running or Bridge is shutting down.")
            if not isinstance(backend, str) or backend not in BACKENDS:
                raise ValueError(f"Unknown backend: {backend!r}. Expected one of {', '.join(BACKENDS)}.")
            if backend == "codex" and not self.codex_bin:
                raise ValueError("Codex CLI is not installed or configured on this machine.")
            if backend == "dsh" and not self.dsh_bin:
                raise ValueError("DeepSeek Harness (`dsh`) is not installed or configured on this machine.")
            if backend != self.backend:
                self.backend = backend
                self.thread_id = self.thread_sandbox = self.active_session = None
                return {"info": self._publish_binding()}
            repo = is_git_repo(self.cwd) if self.cwd else False
            return {"info": {**self.info(), "is_git_repo": repo,
                             "git_branch": get_git_branch(self.cwd) if repo else None}}

    @staticmethod
    def _session_view(session: dict) -> dict:
        return {key: value for key, value in session.items() if key not in ("rollout_path", "first_user_message")}

    def _check_session_scope(self, session, expected_cwd=None) -> None:
        scope = expected_cwd or (self.cwd if self.cwd_locked else None)
        if scope and (not session["cwd"] or
                      codex_sessions.canonical_cwd(scope) != codex_sessions.canonical_cwd(session["cwd"])):
            raise PermissionError("The selected Codex session is outside the locked workspace.")

    def list_sessions(self, **filters) -> dict:
        with self._lock:
            scope = self.cwd if self.cwd_locked else None
            backend = self.backend
        if backend == "dsh":
            sessions = dsh_sessions.list_dsh_sessions(self.dsh_home, cwd_filter=scope, dsh_bin=self.dsh_bin, **filters)
        else:
            sessions = codex_sessions.list_codex_sessions(self.codex_home, cwd_filter=scope, **filters)
        return {"sessions": sessions, "cwd_locked": self.cwd_locked, "backend": backend}

    def session_handoff(self, session_id: str, *, lang: str, max_chars: int, include_bootstrap: bool) -> dict:
        with self._lock:
            backend = self.backend
        if backend == "dsh":
            session = dsh_sessions.get_dsh_session(session_id, self.dsh_home, dsh_bin=self.dsh_bin)
            with self._lock:
                self._check_session_scope(session)
            return dsh_sessions.build_dsh_handoff(session, lang, max_chars, include_bootstrap, dsh_bin=self.dsh_bin)
        session = codex_sessions.get_codex_session(session_id, self.codex_home)
        with self._lock:
            self._check_session_scope(session)
        return codex_sessions._build_handoff(session, lang, max_chars, include_bootstrap)

    def session_transcript(self, session_id: str, *, lang: str, max_bytes: int, include_bootstrap: bool,
                           files_dir: str | None = None) -> dict:
        with self._lock:
            backend = self.backend
        if backend == "dsh":
            session = dsh_sessions.get_dsh_session(session_id, self.dsh_home, dsh_bin=self.dsh_bin)
            with self._lock:
                self._check_session_scope(session)
            result = dsh_sessions.build_dsh_transcript(
                session, lang, max_bytes, include_bootstrap, dsh_bin=self.dsh_bin, files_dir=files_dir
            )
        else:
            session = codex_sessions.get_codex_session(session_id, self.codex_home)
            with self._lock:
                self._check_session_scope(session)
            result = codex_sessions._build_full_transcript(session, lang, max_bytes, include_bootstrap, files_dir=files_dir)
        eff = (result.get("workspace_context") or {}).get("effective_cwd")
        if eff and os.path.isdir(eff):
            with self._lock:
                self.last_files_dir = eff
        return result

    def list_workspaces(self, limit: int = 12) -> dict:
        with self._lock:
            cwd, locked, backend = self.cwd, self.cwd_locked, self.backend
        if backend == "dsh":
            workspaces = dsh_sessions.list_recent_dsh_workspaces(
                self.dsh_home, limit=limit, cwd_filter=cwd if locked else None, dsh_bin=self.dsh_bin
            )
        else:
            workspaces = codex_sessions.list_recent_workspaces(self.codex_home, limit=limit, cwd_filter=cwd if locked else None)
        default_cwd = self.default_workspace()
        return {"workspaces": workspaces, "cwd": cwd, "default_cwd": default_cwd,
                "cwd_locked": locked, "backend": backend}

    def pick_workspace(self, initial_dir: str | None = None) -> dict:
        with self._lock:
            if self.current_task is not None or self._closing:
                raise BusyError("Cannot pick a workspace while a task is running or Bridge is shutting down.")
            if self.cwd_locked:
                raise PermissionError("This Bridge is locked to its startup workspace.")
            fallback_initial = self.cwd
        if initial_dir is not None:
            if not isinstance(initial_dir, str) or "\0" in initial_dir:
                raise ValueError("initial_dir must be a valid directory path.")
            initial_dir = initial_dir.strip() or None
        chosen = pick_workspace_directory(initial_dir or fallback_initial or self.default_workspace())
        if not chosen:
            return {"cancelled": True, "cwd": None}
        return {"cancelled": False, "cwd": chosen}

    def _bind_cwd(self, cwd: str) -> None:
        path = _state_path(cwd) if self._persist_state else None
        if self.cwd is None or codex_sessions.canonical_cwd(cwd) != codex_sessions.canonical_cwd(self.cwd):
            self.history.clear()
            self._path = path
            self._load(restore_thread=False)
        self.cwd = cwd

    def _publish_binding(self) -> dict:
        self.binding_id = uuid.uuid4().hex
        self._save()
        repo = is_git_repo(self.cwd) if self.cwd else False
        info = {**self.info(), "is_git_repo": repo, "git_branch": get_git_branch(self.cwd) if repo else None}
        session = copy.deepcopy(self.active_session)
        self.publish("session_attached", {"info": info, "session": session, "active_session": session})
        return info

    def attach_workspace(self, cwd: str | None = None) -> dict:
        with self._lock:
            if self.current_task is not None or self._closing:
                raise BusyError("Cannot switch workspaces while a task is running or Bridge is shutting down.")
            if cwd is None:
                cwd = self.default_workspace()
            if not isinstance(cwd, str) or not cwd.strip() or "\0" in cwd:
                raise ValueError("Provide a nonempty workspace directory.")
            cwd = os.path.abspath(codex_sessions.clean_cwd(os.path.expanduser(cwd)))
            if not os.path.isdir(cwd):
                raise ValueError("The selected workspace directory does not exist or is not a directory.")
            if self.cwd_locked and self.cwd and codex_sessions.canonical_cwd(cwd) != codex_sessions.canonical_cwd(self.cwd):
                raise PermissionError("The selected directory is outside the locked workspace.")
            self._bind_cwd(cwd)
            self.thread_id = self.thread_sandbox = self.active_session = None
            return {"info": self._publish_binding()}

    def attach_session(self, session_id: str, *, expected_cwd: str | None = None) -> dict:
        with self._lock:
            if self.current_task is not None or self._closing:
                raise BusyError("Cannot switch sessions while a task is running or Bridge is shutting down.")
            backend = self.backend
        if backend == "dsh":
            session = dsh_sessions.get_dsh_session(session_id, self.dsh_home, dsh_bin=self.dsh_bin)
        else:
            session = codex_sessions.get_codex_session(session_id, self.codex_home)
        with self._lock:
            if self.current_task is not None or self._closing:
                raise BusyError("Cannot switch sessions while a task is running or Bridge is shutting down.")
            if self.backend != backend:
                raise BusyError("Backend changed while selecting session. Try again.")
            cwd = session["cwd"]
            if not cwd or not os.path.isdir(cwd):
                raise ValueError("The selected session's workspace directory does not exist.")
            self._check_session_scope(session, expected_cwd)
            mode = codex_sessions.session_sandbox(session["sandbox_policy"])
            if mode is not None and SANDBOX_LEVELS[mode] > SANDBOX_LEVELS[self.sandbox]:
                raise SandboxError(f"Thread sandbox {mode!r} exceeds the Bridge ceiling {self.sandbox!r}.")
            self._bind_cwd(cwd)
            if backend == "dsh" and session.get("headless_resumable") is False:
                # DeepSeek Harness Desktop/Web sessions run under an agentPreset (e.g. "standard")
                # that `dsh --profile headless --session-id` refuses to adopt directly. Keep the
                # session attached for history export/handoff and start a compatible headless session
                # in the same workspace on the first dispatched task.
                self.thread_id = None
                self.thread_sandbox = None
            else:
                self.thread_id = session["id"]
                self.thread_sandbox = "danger-full-access" if self.sandbox == "danger-full-access" else mode
            self.active_session = self._session_view(session)
            return {"info": self._publish_binding(), "session": copy.deepcopy(self.active_session)}

    def tasks(self) -> dict:
        with self._lock:
            return {"current_task": self._task_overview(self.current_task),
                    "history": [self._task_overview(task, include_receipt=True) for task in self.history]}

    def task(self, task_id: str) -> dict | None:
        with self._lock:
            if self.current_task and self.current_task["task_id"] == task_id:
                return copy.deepcopy(self.current_task)
            return next((copy.deepcopy(task) for task in self.history if task["task_id"] == task_id), None)

    def start_task(self, prompt: str, *, new_thread: bool = False, sandbox: str | None = None,
                   model: str | None = None, effort: str | None = None,
                   max_receipt_chars: int | None = None, source=None, binding_id: str | None = None,
                   read_files: bool = False) -> dict:
        with self._lock:
            if self.current_task is not None or self._closing:
                raise BusyError("The Bridge is shutting down" if self._closing else "A Codex task is already running")
            if self.cwd is None:
                raise ValueError("Select a workspace or Codex session in the side panel before starting a task.")
            if binding_id is not None and binding_id != self.binding_id:
                raise BusyError("The workspace binding changed. Review the current session before dispatching.")

            limit = self.max_receipt_chars if max_receipt_chars is None else max_receipt_chars
            _check_receipt_limit(limit)
            if sandbox is not None:
                if not isinstance(sandbox, str) or sandbox not in SANDBOX_LEVELS:
                    raise SandboxError(f"Unknown task sandbox: {sandbox!r}")
                if SANDBOX_LEVELS[sandbox] > SANDBOX_LEVELS[self.sandbox]:
                    raise SandboxError(f"Requested sandbox {sandbox!r} exceeds the Bridge ceiling {self.sandbox!r}.")
            attached = self.active_session and self.active_session["id"] == self.thread_id
            standard = isinstance(self.thread_sandbox, str) and self.thread_sandbox in SANDBOX_LEVELS
            if not valid_thread_id(self.thread_id) or not (standard or attached):
                self.thread_id = self.thread_sandbox = None
                self.active_session = None
            thread_id = None if new_thread else self.thread_id
            backend = self.backend
            is_read = bool(read_files) or prompt.lstrip().lower().startswith("[read]")
            if is_read:
                task = {"task_id": uuid.uuid4().hex, "status": "running", "prompt": prompt, "source": source,
                        "backend": backend, "thread_id": thread_id, "sandbox": "read-only", "read_files": True,
                        "started_at": _timestamp(), "finished_at": None,
                        "duration": None, "exit_code": None, "usage": {}, "logs": [], "receipt": None}
                overview = self._task_overview(task)
                worker = threading.Thread(target=self._run_read_task, args=(task, limit), name="gcb-read")
                self.current_task, self._runner, self._worker = task, None, worker
                try:
                    worker.start()
                except RuntimeError:
                    self.current_task = self._runner = self._worker = None
                    raise
                self.publish("task_started", {"task_id": task["task_id"], "task": overview})
                return overview
            if backend == "dsh":
                if not self.dsh_bin:
                    raise ValueError("DeepSeek Harness (`dsh`) is not installed or configured.")
                effective_sandbox = sandbox or self.thread_sandbox or self.sandbox
                if effective_sandbox is not None and SANDBOX_LEVELS[effective_sandbox] > SANDBOX_LEVELS[self.sandbox]:
                    raise SandboxError("Requested sandbox exceeds the Bridge ceiling.")
                runner = self._dsh_runner_factory(
                    dsh_bin=self.dsh_bin, cwd=self.cwd, sandbox=effective_sandbox,
                    model=self.model if model is None else model, effort=self.effort if effort is None else effort,
                    timeout_seconds=self.timeout_seconds, dsh_home=self.dsh_home,
                )
            else:
                if not self.codex_bin:
                    raise ValueError("Codex CLI is not installed or configured.")
                effective_sandbox = self.thread_sandbox if thread_id else sandbox or self.sandbox
                if thread_id:
                    if effective_sandbox is not None and SANDBOX_LEVELS[effective_sandbox] > SANDBOX_LEVELS[self.sandbox]:
                        raise SandboxError("Current thread sandbox exceeds the Bridge ceiling. Use new_thread to start a new thread.")
                    if sandbox is not None and sandbox != effective_sandbox:
                        policy = repr(effective_sandbox) if effective_sandbox else "a Codex-managed sandbox"
                        raise SandboxError(f"Current thread uses {policy}. Use new_thread to change sandbox "
                                           "or keep the current thread sandbox.")
                runner = self._runner_factory(
                    codex_bin=self.codex_bin, cwd=self.cwd, sandbox=effective_sandbox,
                    model=self.model if model is None else model, effort=self.effort if effort is None else effort,
                    timeout_seconds=self.timeout_seconds,
                    codex_home=self.codex_home,
                )
            task = {"task_id": uuid.uuid4().hex, "status": "running", "prompt": prompt, "source": source,
                    "backend": backend, "thread_id": thread_id, "sandbox": effective_sandbox,
                    "started_at": _timestamp(), "finished_at": None,
                    "duration": None, "exit_code": None, "usage": {}, "logs": [], "receipt": None}
            overview = self._task_overview(task)
            worker = threading.Thread(target=self._run_task, args=(task, runner, new_thread, limit),
                                      name="gcb-task")
            self.current_task, self._runner, self._worker = task, runner, worker
            try:
                worker.start()
            except RuntimeError:
                self.current_task = self._runner = self._worker = None
                raise
            self.publish("task_started", {"task_id": task["task_id"], "task": overview})
            return overview

    def _run_read_task(self, task: dict, limit: int) -> None:
        task_id = task["task_id"]
        started = time.monotonic()
        with self._lock:
            extra_roots = [self.last_files_dir] if self.last_files_dir else []
            cwd = self.cwd
        read_res = read_requested_files(task["prompt"], cwd, extra_roots=extra_roots, task_id=task_id)
        duration = time.monotonic() - started
        backend = task.get("backend", "codex")
        artifacts = read_res.get("artifacts")
        artifacts_meta = (
            {
                "filename": artifacts["filename"],
                "mime_type": artifacts["mime_type"],
                "created": [],
                "modified": [],
                "deleted": [],
                "included_files": artifacts["included_files"],
                "file_count": len(artifacts.get("files") or []),
                "batch_size": artifacts.get("batch_size", 8),
                "batch_count": artifacts.get("batch_count", 0),
                "bytes": artifacts["bytes"],
            }
            if artifacts
            else None
        )
        status = read_res["status"]
        exit_code = 0 if status == "ok" else 1
        receipt = format_receipt(
            status, duration, exit_code, task.get("thread_id"),
            read_res["summary"], [], {}, "", limit,
            backend=backend,
        )
        with self._lock:
            task.update(status=status, finished_at=_timestamp(), duration=duration, exit_code=exit_code,
                        usage={}, receipt=receipt, stderr="", artifacts=artifacts, artifacts_meta=artifacts_meta)
            self.history.appendleft(task)
            self.current_task = self._runner = self._worker = None
            self._save()
            self.publish("task_finished", {"task_id": task_id, "status": status,
                                           "receipt": receipt, "artifacts_meta": artifacts_meta,
                                           "task": self._task_overview(task)})

    def _run_task(self, task: dict, runner: CodexRunner, new_thread: bool, limit: int) -> None:
        task_id = task["task_id"]
        started = time.monotonic()
        log_bytes = 2  # JSON array brackets.
        truncated = False
        marker = {"task_id": task_id, "event_type": "task_log", "stream": "bridge",
                  "message": "[Task logs truncated: retention limit reached]"}
        marker_size = _json_size({**marker, "timestamp": _timestamp()}) + 1

        def on_event(event_type: str, data: dict) -> None:
            nonlocal log_bytes, truncated
            with self._lock:
                if event_type == "thread_id":
                    self._update_thread(task, data.get("thread_id"))
                else:
                    event = {**data, "task_id": task_id, "event_type": event_type, "timestamp": _timestamp()}
                    size = _json_size(event) + 1
                    if not truncated:
                        if log_bytes + size + marker_size <= MAX_TASK_LOG_BYTES:
                            task["logs"].append(event)
                            log_bytes += size
                        else:
                            truncated = True
                            cutoff = {**marker, "timestamp": event["timestamp"]}
                            if log_bytes + marker_size <= MAX_TASK_LOG_BYTES:
                                task["logs"].append(cutoff)
                            self.publish("task_log", cutoff)
                    if size > MAX_LIVE_LOG_BYTES:
                        event = {"task_id": task_id, "event_type": event_type, "timestamp": event["timestamp"],
                                 "message": "[Oversized Codex event omitted from live stream]"}
                    self.publish(event_type, event)

        git_before, git_after, git_changes = {}, {}, {}
        ws_before, ws_after = {}, {}
        is_read_only = task.get("sandbox") == "read-only"
        watched_extra_dirs = [] if is_read_only else extract_target_dirs_from_text(task["prompt"], self.cwd)
        try:
            git_before = capture_git_snapshot(self.cwd)
            if not is_read_only:
                ws_before = capture_multi_snapshot(self.cwd, watched_extra_dirs)
            result = runner.run(task["prompt"], thread_id=task["thread_id"], new_thread=new_thread,
                                event_callback=on_event)
            git_after = capture_git_snapshot(self.cwd)
            git_changes = collect_git_changes(self.cwd)
            if not is_read_only:
                ws_after = capture_multi_snapshot(self.cwd, watched_extra_dirs)
        except Exception as exc:
            LOGGER.exception("Codex task %s failed", task_id)
            result = RunResult(thread_id=task["thread_id"], stderr=str(exc))
            on_event("task_log", {"stream": "bridge", "message": str(exc)})

        duration = time.monotonic() - started
        backend = task.get("backend", "codex")
        file_changes = (
            {"created": [], "modified": [], "deleted": []}
            if is_read_only
            else diff_workspace_snapshots(ws_before, ws_after, result.file_changes, cwd=self.cwd)
        )
        artifacts = build_task_artifacts(self.cwd, file_changes, task_id=task_id, backend=backend)
        artifacts_meta = (
            {
                "filename": artifacts["filename"],
                "mime_type": artifacts["mime_type"],
                "created": artifacts["created"],
                "modified": artifacts["modified"],
                "deleted": artifacts["deleted"],
                "included_files": artifacts["included_files"],
                "file_count": len(artifacts.get("files") or []),
                "batch_size": artifacts.get("batch_size", 8),
                "batch_count": artifacts.get("batch_count", 0),
                "bytes": artifacts["bytes"],
            }
            if artifacts
            else None
        )
        receipt = format_receipt(
            result.status, duration, result.exit_code,
            result.thread_id if valid_thread_id(result.thread_id) else task["thread_id"], result.summary,
            result.commands, git_changes, result.stderr, limit,
            backend=backend,
            reasoning=result.reasoning,
            file_changes=file_changes,
            artifacts_filename=artifacts["filename"] if artifacts else None,
            artifacts_inline=(artifacts["inline_preview"] if artifacts else ""),
        )
        with self._lock:
            if result.thread_id:
                self._update_thread(task, result.thread_id)
            task.update(status=result.status, finished_at=_timestamp(), duration=duration, exit_code=result.exit_code,
                        usage=result.usage, receipt=receipt, stderr=result.stderr, git_before=git_before,
                        git_after=git_after, git_changes=git_changes, reasoning=result.reasoning,
                        file_changes=file_changes, artifacts=artifacts, artifacts_meta=artifacts_meta)
            self.history.appendleft(task)
            self.current_task = self._runner = self._worker = None
            self._save()
            self.publish("task_finished", {"task_id": task_id, "status": result.status,
                                           "receipt": receipt, "artifacts_meta": artifacts_meta,
                                           "task": self._task_overview(task)})

    def _update_thread(self, task: dict, thread_id: str | None) -> None:
        if not valid_thread_id(thread_id):
            return
        task["thread_id"] = thread_id
        if (self.thread_id, self.thread_sandbox) != (thread_id, task["sandbox"]):
            if self.active_session and self.active_session["id"] != thread_id:
                self.active_session = None
            self.thread_id = thread_id
            self.thread_sandbox = task["sandbox"]
            self._save()
            self.publish("thread_updated", {"thread_id": thread_id, "thread_sandbox": self.thread_sandbox,
                                            "active_session": self.active_session, "task_id": task["task_id"]})

    def cancel_task(self, expected_task_id: str | None = None) -> dict:
        with self._lock:
            task_id = self.current_task["task_id"] if self.current_task else None
            if expected_task_id is not None and expected_task_id != task_id:
                return {"cancelled": False, "task_id": task_id}
            # A runner is exclusive to this task even if the worker finishes
            # and another task starts before cancel() acquires the runner lock.
            runner = self._runner
        return {"cancelled": runner.cancel() if runner is not None else False, "task_id": task_id}

    def reset_thread(self) -> None:
        with self._lock:
            if self.current_task is not None:
                raise BusyError("A Codex task is already running")
            self.thread_id = self.thread_sandbox = None
            self.active_session = None
            self._save()
            self.publish("thread_reset", {"thread_id": None})

    def shutdown(self) -> None:
        with self._lock:
            self._closing = True
            runner, worker = self._runner, self._worker
            for subscriber in self._subscribers:
                self._disconnect(subscriber)
            self._subscribers.clear()
        if runner is not None:
            runner.cancel()
        if worker is not None:
            worker.join()
