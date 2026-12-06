from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable

from .codex_runner import (
    MAX_EVENT_BYTES,
    SANDBOX_LEVELS,
    RunResult,
    _read_stderr,
    _read_stdout,
    _terminate_tree,
    _write_prompt,
    valid_thread_id,
)
from .dsh_locator import resolve_dsh_invocation
from .process_args import executable_command


_EXIT_CODE_RE = re.compile(r"\[(?:status: [^,\]]+,\s*)?exit code:\s*(-?\d+)\]", re.I)


def _yaml_scalar(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _extract_exit_code(result_text: str) -> int | None:
    matches = _EXIT_CODE_RE.findall(result_text)
    if not matches:
        return None
    try:
        return int(matches[-1])
    except ValueError:
        return None


def _summarize_tool_call(tool: str, payload: object) -> str:
    if isinstance(payload, dict):
        command = payload.get("command") or payload.get("cmd")
        if isinstance(command, str) and command.strip():
            return command.strip()
        path = payload.get("path") or payload.get("file_path") or payload.get("file")
        if isinstance(path, str) and path.strip():
            return f"{tool}: {path.strip()}"
        desc = payload.get("description") or payload.get("query") or payload.get("pattern")
        if isinstance(desc, str) and desc.strip():
            return f"{tool}: {desc.strip()}"
    return tool


class _DshEventStream:
    def __init__(self, result: RunResult, emit: Callable[[str, dict], None]):
        self.result = result
        self.emit = emit
        self.text_parts: list[str] = []
        self.final_text = ""
        self.raw = deque(maxlen=200)
        self.failed = False
        self.completed = False
        self.error_messages: list[str] = []
        self._pending_calls: dict[str, dict] = {}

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
        if kind == "session":
            session_id = event.get("sessionId")
            if valid_thread_id(session_id):
                self.result.thread_id = session_id
                self.emit("thread_id", {"thread_id": session_id})
            else:
                self.emit("task_log", {"stream": "bridge", "message": "Ignored invalid DeepSeek Harness session ID"})
        elif kind == "status":
            phase = str(event.get("phase") or "")
            if phase == "turn_start":
                self.emit("task_progress", {"type": "turn.started", "message": "Turn started"})
            elif phase == "step_end":
                usage = event.get("usage")
                if isinstance(usage, dict):
                    self.result.usage = usage
            elif phase == "turn_end":
                reason = event.get("reason")
                if isinstance(reason, dict) and reason.get("kind") == "error":
                    self.failed = True
                    self._record_reason_error(reason)
                else:
                    self.completed = True
                    self.emit("task_progress", {"type": "turn.completed", "message": "Turn completed", "usage": self.result.usage})
        elif kind == "thinking":
            text = event.get("text")
            if isinstance(text, str) and text.strip():
                thought = text.strip()
                if len(self.result.reasoning) < 20 and (not self.result.reasoning or self.result.reasoning[-1] != thought[:800]):
                    self.result.reasoning.append(thought[:800])
                preview = thought.splitlines()[0][:200]
                self.emit("task_progress", {"type": "item.completed", "item_type": "reasoning", "message": preview})
        elif kind == "text":
            text = event.get("text")
            if isinstance(text, str) and text:
                self.text_parts.append(text)
                if text.strip():
                    self.emit("task_progress", {"type": "item.completed", "item_type": "agent_message", "message": text})
        elif kind == "tool_call":
            call_id = str(event.get("callId") or "")
            tool = str(event.get("tool") or "tool")
            tool_input = event.get("input")
            if isinstance(tool_input, dict) and any(k in tool.lower() for k in ("write", "edit", "patch", "create", "replace", "file")):
                for key in ("path", "file_path", "file", "target_file"):
                    val = tool_input.get(key)
                    if isinstance(val, str) and val.strip() and val.strip() not in self.result.file_changes:
                        self.result.file_changes.append(val.strip())
            summary = _summarize_tool_call(tool, tool_input)
            entry = {"command": summary, "exit_code": None, "status": "running", "tool": tool}
            if call_id:
                self._pending_calls[call_id] = entry
            self.result.commands.append(entry)
            self.emit("task_progress", {"type": "item.started", "item_type": "command_execution", "message": summary})
        elif kind == "tool_result":
            call_id = str(event.get("callId") or "")
            status = str(event.get("status") or "completed")
            raw_result = event.get("result")
            output = raw_result if isinstance(raw_result, str) else json.dumps(raw_result, ensure_ascii=False) if raw_result is not None else ""
            exit_code = _extract_exit_code(output)
            if exit_code is None:
                exit_code = 0 if status == "completed" else 1
            entry = self._pending_calls.pop(call_id, None)
            if entry is not None:
                entry["exit_code"] = exit_code
                entry["status"] = status
                message = entry["command"]
            else:
                message = "tool_result"
            progress = {
                "type": "item.completed",
                "item_type": "command_execution",
                "message": message,
                "exit_code": exit_code,
                "status": status,
            }
            if output.strip():
                progress["aggregated_output"] = output[:8000]
            self.emit("task_progress", progress)
        elif kind == "final":
            session_id = event.get("sessionId")
            if valid_thread_id(session_id) and not self.result.thread_id:
                self.result.thread_id = session_id
                self.emit("thread_id", {"thread_id": session_id})
            text = event.get("text")
            if isinstance(text, str) and text.strip():
                self.final_text = text.strip()
            reason = event.get("reason")
            if isinstance(reason, dict) and reason.get("kind") == "error":
                self.failed = True
                self._record_reason_error(reason)
            elif not self.failed:
                self.completed = True
        else:
            self.emit("task_progress", {"type": kind, "message": kind})

    def _record_reason_error(self, reason: dict) -> None:
        err = reason.get("error")
        if isinstance(err, dict):
            msg = err.get("message") or err.get("code") or str(err)
        else:
            msg = str(err or reason)
        msg = str(msg).strip()
        if msg and msg not in self.error_messages:
            self.error_messages.append(msg)
            self.emit("task_log", {"type": "error", "stream": "stdout", "message": msg})


class DshRunner:
    def __init__(self, dsh_bin: str, cwd: str, sandbox: str | None = "danger-full-access",
                 model: str | None = None, effort: str | None = None,
                 thread_id: str | None = None, timeout_seconds: float = 1200,
                 dsh_home: str | None = None):
        if thread_id is not None and not valid_thread_id(thread_id):
            raise ValueError(f"Invalid DeepSeek Harness session ID: {thread_id!r}")
        if sandbox is not None and sandbox not in SANDBOX_LEVELS:
            raise ValueError(f"Unknown sandbox mode: {sandbox!r}")
        self.dsh_bin = dsh_bin
        self.cwd = cwd
        self.sandbox = sandbox
        self.model = model
        self.effort = effort
        self.thread_id = thread_id
        self.timeout_seconds = timeout_seconds
        self.dsh_home = dsh_home
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._cancelled = False

    def _build_patch_yaml(self) -> str:
        # Re-enable local credentials service so `dsh --profile headless` reuses
        # the API key stored by DeepSeek Harness Desktop / Web without extra setup.
        entries = [
            "- id: credentials\n  disabled: false",
        ]
        if self.model:
            entries.append(
                f"- id: agent-default-model\n  config:\n    model: {_yaml_scalar(self.model)}"
            )
        return "\n".join(entries) + "\n"

    def build_command(self, patch_path: str, thread_id: str | None = None) -> tuple[list[str], dict[str, str]]:
        prefix, extra_env = resolve_dsh_invocation(self.dsh_bin)
        cmd = [*prefix, "--profile", "headless", "--patch", patch_path, "--json"]
        if self.sandbox:
            cmd.extend(["--permission-mode", self.sandbox])
        cmd.extend(["--approval-policy", "never"])
        active_thread = thread_id if thread_id is not None else self.thread_id
        if active_thread:
            cmd.extend(["--session-id", active_thread])
        cmd.append("-")
        return cmd, extra_env

    def cancel(self) -> None:
        with self._lock:
            self._cancelled = True
            proc = self._proc
        if proc is not None:
            _terminate_tree(proc)

    def run(self, prompt: str, *, thread_id: str | None = None, new_thread: bool = False,
            event_callback: Callable[[str, dict], None] | None = None,
            on_event: Callable[[str, dict], None] | None = None) -> RunResult:
        started = time.monotonic()
        active_thread = None if new_thread else (thread_id if thread_id is not None else self.thread_id)
        if active_thread is not None and not valid_thread_id(active_thread):
            raise ValueError(f"Invalid DeepSeek Harness session ID: {active_thread!r}")
        result = RunResult(thread_id=active_thread)
        emit = event_callback or on_event or (lambda _kind, _payload: None)

        patch_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", prefix="gcb-dsh-patch-", suffix=".yml", delete=False
            ) as handle:
                handle.write(self._build_patch_yaml())
                patch_path = handle.name

            raw_cmd, extra_env = self.build_command(patch_path, thread_id=active_thread)
            cmd = executable_command(raw_cmd)
            env = os.environ.copy()
            env.update(extra_env)
            if self.dsh_home:
                env["DSH_HOME"] = self.dsh_home

            with self._lock:
                if self._cancelled:
                    result.status = "cancelled"
                    result.duration = time.monotonic() - started
                    return result
                kwargs: dict = {
                    "cwd": self.cwd,
                    "env": env,
                    "stdin": subprocess.PIPE,
                    "stdout": subprocess.PIPE,
                    "stderr": subprocess.PIPE,
                }
                if os.name == "nt":
                    kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
                else:
                    kwargs["start_new_session"] = True
                proc = subprocess.Popen(cmd, **kwargs)
                self._proc = proc

            lines: queue.Queue = queue.Queue(maxsize=256)
            diagnostics: deque = deque(maxlen=500)
            finished = threading.Event()
            stream = _DshEventStream(result, emit)
            timed_out = False

            writer = threading.Thread(target=_write_prompt, args=(proc.stdin, prompt.encode("utf-8")), daemon=True)
            out_reader = threading.Thread(target=_read_stdout, args=(proc.stdout, lines, finished), daemon=True)
            err_reader = threading.Thread(target=_read_stderr, args=(proc.stderr, diagnostics), daemon=True)
            for thread in (writer, out_reader, err_reader):
                thread.start()

            deadline = started + self.timeout_seconds
            eof = False
            while not eof:
                if self._cancelled:
                    _terminate_tree(proc)
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    _terminate_tree(proc)
                    break
                try:
                    line = lines.get(timeout=min(0.25, remaining))
                except queue.Empty:
                    if proc.poll() is not None and not out_reader.is_alive():
                        break
                    continue
                if line is None:
                    eof = True
                else:
                    stream.handle(line)

            finished.set()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _terminate_tree(proc)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass

            for thread in (writer, out_reader, err_reader):
                thread.join(timeout=2)

            result.exit_code = proc.returncode if proc.returncode is not None else -1
            stderr_text = "".join(diagnostics).strip()
            if stream.error_messages:
                combined_errors = "\n".join(stream.error_messages)
                result.stderr = f"{combined_errors}\n\n{stderr_text}".strip() if stderr_text else combined_errors
            else:
                result.stderr = stderr_text

            if self._cancelled:
                result.status = "cancelled"
            elif timed_out:
                result.status = "timeout"
            elif result.exit_code == 0 and not stream.failed:
                result.status = "ok"
            else:
                result.status = "failed"

            result.summary = (
                stream.final_text
                or "".join(stream.text_parts).strip()
                or "\n".join(stream.raw).strip()
            )
            result.duration = time.monotonic() - started
            return result
        finally:
            with self._lock:
                self._proc = None
            if patch_path:
                try:
                    Path(patch_path).unlink(missing_ok=True)
                except OSError:
                    pass
