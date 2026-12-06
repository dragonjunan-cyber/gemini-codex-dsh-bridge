from __future__ import annotations

import json
import os
import queue
import re
import signal
import subprocess
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .process_args import executable_command, windows_system_binary


SANDBOX_LEVELS = {"read-only": 0, "workspace-write": 1, "danger-full-access": 2}
MAX_EVENT_BYTES = 256 * 1024


def valid_thread_id(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._][A-Za-z0-9._-]{0,127}", value) is not None


@dataclass
class RunResult:
    status: str = "failed"
    exit_code: int = -1
    duration: float = 0.0
    thread_id: str | None = None
    summary: str = ""
    commands: list[dict] = field(default_factory=list)
    reasoning: list[str] = field(default_factory=list)
    file_changes: list[str] = field(default_factory=list)
    usage: dict = field(default_factory=dict)
    stderr: str = ""


def _terminate_tree(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        if proc.poll() is None:
            try:
                result = subprocess.run(
                    [windows_system_binary("taskkill.exe"), "/F", "/T", "/PID", str(proc.pid)],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=5, creationflags=subprocess.CREATE_NO_WINDOW,
                )
                if result.returncode == 0:
                    return
            except (OSError, subprocess.TimeoutExpired):
                pass
        from .windows_processes import terminate_descendants

        terminate_descendants(proc.pid)
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except OSError:
            pass
    try:
        proc.kill()
    except ProcessLookupError:
        pass


def _write_prompt(pipe, prompt: bytes) -> None:
    try:
        with pipe:
            pipe.write(prompt)
    except OSError:
        # A cancelled or early-exiting child may close stdin during the write.
        pass


def _read_stdout(pipe, lines: queue.Queue, finished: threading.Event) -> None:
    def enqueue(line: str | None) -> None:
        while not finished.is_set():
            try:
                lines.put(line, timeout=0.1)
                return
            except queue.Full:
                continue

    try:
        with pipe:
            while not finished.is_set() and (line := pipe.readline(MAX_EVENT_BYTES + 1)):
                if len(line) > MAX_EVENT_BYTES:
                    enqueue("[oversized Codex output line omitted]")
                    while line and not line.endswith(b"\n") and not finished.is_set():
                        line = pipe.readline(MAX_EVENT_BYTES + 1)
                else:
                    enqueue(line.decode("utf-8", errors="replace").rstrip("\r\n"))
    finally:
        enqueue(None)


def _read_stderr(pipe, diagnostics: deque) -> None:
    with pipe:
        for chunk in iter(lambda: pipe.readline(4096), b""):
            diagnostics.append(chunk.decode("utf-8", errors="replace"))


class _EventStream:
    def __init__(self, result: RunResult, emit: Callable[[str, dict], None]):
        self.result = result
        self.emit = emit
        self.agent_message = ""
        self.raw = deque(maxlen=200)
        self.failed = False
        self.error = False
        self.completed = False

    def handle(self, line: str) -> None:
        if not line.strip():
            return
        try:
            event = json.loads(line)
        except ValueError:
            event = None
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            self.raw.append(line)
            self.emit("task_log", {"stream": "stdout", "message": line})
            return

        kind = event["type"]
        if kind == "thread.started":
            if not valid_thread_id(event.get("thread_id")):
                self.emit("task_log", {"stream": "bridge", "message": "Ignored invalid Codex thread ID"})
                return
            self.result.thread_id = event["thread_id"]
            self.emit("thread_id", {"thread_id": self.result.thread_id})
        elif kind in ("item.started", "item.updated", "item.completed") and isinstance(event.get("item"), dict):
            self._item(kind, event["item"])
        elif kind == "turn.completed":
            self.completed = True
            usage = event.get("usage")
            if isinstance(usage, dict):
                self.result.usage = usage
            self.emit("task_progress", {"type": kind, "message": "Turn completed", "usage": self.result.usage})
        elif kind in ("turn.failed", "error"):
            self.failed |= kind == "turn.failed"
            self.error |= kind == "error"
            error = event.get("error") or event.get("message") or kind
            message = error.get("message", error) if isinstance(error, dict) else error
            self.emit("task_log", {"type": kind, "stream": "stdout", "message": str(message)})
        else:
            message = "Turn started" if kind == "turn.started" else kind
            self.emit("task_progress", {"type": kind, "message": message})

    def _item(self, kind: str, item: dict) -> None:
        item_type = item.get("type")
        progress = {"type": kind, "item_type": item_type, "item_id": item.get("id")}
        message = str(item_type or "Item")
        if item_type in ("agent_message", "reasoning") and isinstance(item.get("text"), str):
            message = item["text"]
            if item_type == "agent_message" and message.strip():
                self.agent_message = message
            elif item_type == "reasoning" and kind == "item.completed" and message.strip():
                thought = message.strip()
                if len(self.result.reasoning) < 20 and (not self.result.reasoning or self.result.reasoning[-1] != thought):
                    self.result.reasoning.append(thought[:800])
        elif item_type == "command_execution":
            command = {
                "command": item.get("command", ""), "aggregated_output": item.get("aggregated_output", ""),
                "exit_code": item.get("exit_code"),
            }
            progress.update(command)
            message = str(command["command"]) or message
            if kind == "item.completed" and len(self.result.commands) <= 10:
                self.result.commands.append(command)
        elif item_type == "file_change":
            changes = item.get("changes")
            files = [change["path"] for change in changes
                     if isinstance(change, dict) and isinstance(change.get("path"), str)] if isinstance(changes, list) else []
            for path in files:
                if path not in self.result.file_changes:
                    self.result.file_changes.append(path)
            progress["files"] = files
            message = ", ".join(files) or message
        elif item_type == "mcp_tool_call":
            progress.update(server=item.get("server"), tool=item.get("tool"), status=item.get("status"))
            message = " / ".join(str(item[key]) for key in ("server", "tool") if item.get(key)) or message
        self.emit("task_progress", {**progress, "message": message})


class CodexRunner:
    """Run one Codex task, with cancellation available before and during run()."""

    def __init__(self, codex_bin: str, cwd: str, sandbox: str | None = "workspace-write",
                 model: str | None = None, effort: str | None = None, timeout_seconds: float = 1200,
                 codex_home: str | None = None):
        if sandbox is not None and sandbox not in SANDBOX_LEVELS:
            raise ValueError(f"Unknown Codex sandbox: {sandbox!r}")
        self.codex_bin = codex_bin
        self.cwd = cwd
        self.sandbox = sandbox
        self.model = model
        self.effort = effort
        self.timeout_seconds = timeout_seconds
        self.codex_home = codex_home
        self._lock = threading.Lock()
        self._process: subprocess.Popen | None = None
        self._stop_status: str | None = None
        self._started = False
        self._finished = False

    def cancel(self) -> bool:
        return self._stop("cancelled")

    def _stop(self, status: str) -> bool:
        with self._lock:
            if self._finished or self._stop_status is not None:
                return False
            self._stop_status = status
            if self._process is not None:
                _terminate_tree(self._process)
            return True

    def _arguments(self, last_message: Path, thread_id: str | None) -> list[str]:
        if thread_id:
            args = [self.codex_bin, "exec", "resume", "--json", "--skip-git-repo-check", "-o", str(last_message)]
            if self.sandbox == "danger-full-access":
                args.append("--dangerously-bypass-approvals-and-sandbox")
            elif self.sandbox is not None:
                # Pin the recorded sandbox via config. Resume does not rely on the
                # current Codex config default or require the exec-only -s flag.
                args.extend(["-c", f"sandbox_mode={self.sandbox}"])
        else:
            if self.sandbox is None:
                raise ValueError("A valid attached thread is required to inherit a Codex sandbox.")
            args = [self.codex_bin, "exec", "--json", "-C", self.cwd]
            if self.sandbox == "danger-full-access":
                args.append("--dangerously-bypass-approvals-and-sandbox")
            else:
                args.extend(["-s", self.sandbox])
            args.extend(["--skip-git-repo-check", "-o", str(last_message)])
        if self.model:
            args.extend(["-m", self.model])
        if self.effort:
            args.extend(["-c", f"model_reasoning_effort={self.effort}"])
        if thread_id:
            args.append(thread_id)
        return [*args, "-"]

    def run(self, prompt: str, thread_id: str | None = None, new_thread: bool = False,
            event_callback: Callable[[str, dict], None] | None = None) -> RunResult:
        started = time.monotonic()
        with self._lock:
            if self._started:
                raise RuntimeError("Each CodexRunner instance runs one task.")
            self._started = True

        result = RunResult(thread_id=thread_id if not new_thread and valid_thread_id(thread_id) else None)
        stream = _EventStream(result, event_callback or (lambda event_type, data: None))
        diagnostics = deque(maxlen=200)
        try:
            prompt_utf8 = prompt.encode("utf-8")
            with tempfile.TemporaryDirectory(prefix="gcb-codex-") as directory:
                last_message = Path(directory) / "last-message.txt"
                self._execute(prompt_utf8, self._arguments(last_message, result.thread_id), stream, diagnostics,
                              started + self.timeout_seconds)
                try:
                    output_file = last_message.read_text(encoding="utf-8", errors="replace").strip()
                except FileNotFoundError:
                    output_file = ""
                except OSError as exc:
                    diagnostics.append(f"Could not read Codex final message: {exc}\n")
                    output_file = ""
                result.summary = output_file or stream.agent_message.strip() or "\n".join(stream.raw).strip()
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            diagnostics.append(f"{exc}\n")
        finally:
            with self._lock:
                self._finished = True
                if self._stop_status:
                    result.status = self._stop_status
            result.duration = time.monotonic() - started
            result.stderr = "".join(diagnostics.copy()).strip()
        return result

    def _execute(self, prompt: bytes, args: list[str], stream: _EventStream, diagnostics: deque, deadline: float) -> None:
        with self._lock:
            if self._stop_status:
                return
            proc = subprocess.Popen(
                executable_command(args), cwd=self.cwd, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=os.name != "nt",
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                env={**os.environ, "CODEX_HOME": self.codex_home} if self.codex_home else None,
            )
            self._process = proc

        lines = queue.Queue(maxsize=32)
        readers_finished = threading.Event()
        workers = [
            threading.Thread(target=_read_stdout, args=(proc.stdout, lines, readers_finished), daemon=True),
            threading.Thread(target=_read_stderr, args=(proc.stderr, diagnostics), daemon=True),
            threading.Thread(target=_write_prompt, args=(proc.stdin, prompt), daemon=True),
        ]
        started_workers = []
        try:
            for worker in workers:
                worker.start()
                started_workers.append(worker)
            stdout_closed = False
            stop_deadline = None
            while True:
                now = time.monotonic()
                if now >= deadline and not self._stop_status:
                    self._stop("timeout")
                if self._stop_status:
                    if stop_deadline is None:
                        stop_deadline = now + 2
                    elif now >= stop_deadline:
                        break
                if stdout_closed:
                    if proc.poll() is not None and not workers[1].is_alive():
                        break
                    time.sleep(0.05)
                    continue
                try:
                    line = lines.get(timeout=0.05)
                except queue.Empty:
                    continue
                if line is None:
                    stdout_closed = True
                else:
                    stream.handle(line)
        finally:
            readers_finished.set()
            with self._lock:
                if proc.poll() is None:
                    _terminate_tree(proc)
                try:
                    stream.result.exit_code = proc.wait(timeout=5)
                finally:
                    self._process = None
            for worker in started_workers:
                worker.join(timeout=1)
            for pipe, worker in zip((proc.stdout, proc.stderr, proc.stdin), workers):
                if worker not in started_workers:
                    pipe.close()

        if stream.result.exit_code == 0 and not stream.failed and (not stream.error or stream.completed):
            stream.result.status = "ok"
