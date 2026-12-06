import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from bridge.codex_locator import get_codex_version
from bridge.codex_runner import CodexRunner


FAKE_CODEX = '''\
import json
import os
import subprocess
import sys
import time
from pathlib import Path

def emit(kind, **data):
    print(json.dumps({'type': kind, **data}), flush=True)

args = sys.argv[1:]
if args == ['--version']:
    print('codex-cli 0.0.1-test')
    sys.exit(0)

prompt = sys.stdin.buffer.read().decode('utf-8')
Path('invocation.json').write_text(json.dumps({'args': args, 'cwd': os.getcwd(), 'prompt': prompt,
                                             'codex_home': os.environ.get('CODEX_HOME')}), encoding='utf-8')
if prompt == 'sleep':
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(90)'])
    emit('thread.started', thread_id=f'{os.getpid()}.{child.pid}')
    time.sleep(90)
    sys.exit(0)

print('non-JSON startup line', flush=True)
if prompt == 'raw':
    sys.exit(0)

sys.stderr.write('diagnostic noise\\n' * 12000)
sys.stderr.write('{"type":"thread.started","thread_id":"stderr-not-an-event"}\\n')
sys.stderr.flush()
emit('thread.started', thread_id=args[-2] if args[1:2] == ['resume'] else 'new-thread-123')
emit('turn.started')
emit('item.started', item={'id': '1', 'type': 'reasoning', 'text': 'Planning'})
emit('item.updated', item={'id': '1', 'type': 'reasoning', 'text': 'Checking files'})
emit('item.completed', item={'type': 'command_execution', 'command': 'git status', 'aggregated_output': 'clean', 'exit_code': 0})
emit('item.completed', item={'type': 'file_change', 'changes': [{'path': 'notes.txt', 'kind': 'update'}]})
emit('item.completed', item={'type': 'mcp_tool_call', 'server': 'demo', 'tool': 'lookup', 'status': 'completed'})
emit('item.completed', item={'type': 'agent_message', 'text': 'Earlier agent response'})
emit('item.completed', item={'type': 'agent_message', 'text': 'Last agent response'})

if prompt == 'fail':
    emit('error', message='Something went wrong')
    emit('turn.failed', error={'message': 'Turn failure'})
    sys.exit(0)

emit('turn.completed', usage={'input_tokens': 15, 'output_tokens': 7})
if prompt != 'no file':
    Path(args[args.index('-o') + 1]).write_text('Final file response', encoding='utf-8')
'''


def process_alive(pid):
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
        finally:
            kernel.CloseHandle(handle)

    try:
        os.kill(pid, 0)
        stat = Path(f"/proc/{pid}/stat")
        return not stat.exists() or stat.read_text().rsplit(")", 1)[-1].split()[0] != "Z"
    except ProcessLookupError:
        return False
    except FileNotFoundError:
        return False


def make_fake_codex(directory):
    script = directory / "fake_codex.py"
    script.write_text(FAKE_CODEX, encoding="utf-8")
    if os.name == "nt":
        binary = directory / "fake codex.cmd"
        binary.write_text(f'@echo off\n"{sys.executable}" "%~dp0fake_codex.py" %*\n', encoding="utf-8")
    else:
        binary = directory / "fake codex"
        binary.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(script))} \"$@\"\n",
                          encoding="utf-8")
        binary.chmod(0o755)
    return binary


class CodexRunnerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="gcb-test-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.cwd = self.root / "work & space"
        self.cwd.mkdir()
        self.binary = make_fake_codex(self.root)

    def runner(self, **kwargs):
        return CodexRunner(str(self.binary), str(self.cwd), **kwargs)

    def invocation(self):
        record = json.loads((self.cwd / "invocation.json").read_text(encoding="utf-8"))
        message_file = Path(record["args"][record["args"].index("-o") + 1])
        self.assertFalse(message_file.parent.exists(), "temporary output directory leaked")
        return record

    def test_first_turn_argv_stdin_events_stderr_and_final_file(self):
        events = []
        prompt = 'Unicode 中文 🐍 and "quotes"\n' + ("& < > % ^ | \\ " * 9000)
        result = self.runner(model="fake/model", effort="high").run(
            prompt, event_callback=lambda kind, data: events.append((kind, data)))
        self.assertEqual(result.status, "ok", result.stderr)
        record = self.invocation()
        args = record["args"]
        self.assertEqual(args[:9], ["exec", "--json", "-C", str(self.cwd), "-s", "workspace-write",
                                    "--skip-git-repo-check", "-o", args[8]])
        self.assertEqual(args[9:], ["-m", "fake/model", "-c", "model_reasoning_effort=high", "-"])
        self.assertEqual(record["cwd"], str(self.cwd))
        self.assertEqual(record["prompt"], prompt)
        self.assertEqual(result.summary, "Final file response")
        self.assertEqual(result.thread_id, "new-thread-123")
        self.assertIn("diagnostic noise", result.stderr)
        self.assertIn("stderr-not-an-event", result.stderr)
        self.assertNotIn("stderr-not-an-event", repr(events))
        self.assertEqual(result.usage, {"input_tokens": 15, "output_tokens": 7})
        self.assertEqual(result.commands, [{"command": "git status", "aggregated_output": "clean", "exit_code": 0}])
        self.assertIn(("thread_id", {"thread_id": "new-thread-123"}), events)
        self.assertIn(("task_log", {"stream": "stdout", "message": "non-JSON startup line"}), events)
        progress = [data for kind, data in events if kind == "task_progress"]
        self.assertIn("turn.started", [data["type"] for data in progress])
        self.assertIn("turn.completed", [data["type"] for data in progress])
        self.assertIn(["notes.txt"], [data.get("files") for data in progress])
        self.assertIn("demo / lookup", [data["message"] for data in progress])

    def test_resume_argv_and_agent_message_fallback(self):
        result = self.runner(model="test", effort="low", sandbox="read-only").run("no file", thread_id="existing-thread")
        self.assertEqual(result.status, "ok", result.stderr)
        record = self.invocation()
        args = record["args"]
        self.assertEqual(args, ["exec", "resume", "--json", "--skip-git-repo-check", "-o", args[5],
                                "-c", "sandbox_mode=read-only",
                                "-m", "test", "-c", "model_reasoning_effort=low", "existing-thread", "-"])
        self.assertEqual(record["cwd"], str(self.cwd))
        self.assertEqual(result.summary, "Last agent response")

    def test_new_thread_and_raw_output_fallback(self):
        result = self.runner().run("raw", thread_id="old-thread", new_thread=True)
        self.assertEqual(result.status, "ok", result.stderr)
        self.assertEqual(self.invocation()["args"][:2], ["exec", "--json"])
        self.assertEqual(result.summary, "non-JSON startup line")
        self.assertIsNone(result.thread_id)

    def test_invalid_thread_id_cannot_become_a_resume_argument(self):
        result = self.runner().run("raw", thread_id="--invalid")
        self.assertEqual(result.status, "ok", result.stderr)
        self.assertEqual(self.invocation()["args"][:2], ["exec", "--json"])
        self.assertIsNone(result.thread_id)

    def test_failed_turn_and_version(self):
        self.assertEqual(get_codex_version(str(self.binary)), "codex-cli 0.0.1-test")
        events = []
        result = self.runner().run("fail", event_callback=lambda kind, data: events.append((kind, data)))
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.exit_code, 0)
        self.assertTrue(any(data.get("message") == "Turn failure" for _, data in events))
        self.invocation()

    def _check_processes_ended(self, pids):
        self.assertEqual(len(pids), 2)
        deadline = time.monotonic() + 3
        while any(process_alive(pid) for pid in pids) and time.monotonic() < deadline:
            time.sleep(0.05)
        survivors = [pid for pid in pids if process_alive(pid)]
        for pid in survivors:
            try:
                os.kill(pid, signal.SIGTERM if os.name == "nt" else signal.SIGKILL)
            except ProcessLookupError:
                pass
        self.assertEqual(survivors, [])

    def test_cancel_kills_process_tree(self):
        runner = self.runner(timeout_seconds=10)
        ready = threading.Event()
        pids, result = [], []

        def event_callback(kind, data):
            if kind == "thread_id":
                pids.extend(map(int, data["thread_id"].split(".")))
                ready.set()

        worker = threading.Thread(target=lambda: result.append(runner.run("sleep", event_callback=event_callback)))
        worker.start()
        try:
            self.assertTrue(ready.wait(5), "fake Codex did not start")
            self.assertTrue(runner.cancel())
        finally:
            runner.cancel()
            worker.join(12)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result[0].status, "cancelled")
        self._check_processes_ended(pids)
        self.invocation()

    def test_cancel_before_launch(self):
        runner = self.runner()
        self.assertTrue(runner.cancel())
        self.assertEqual(runner.run("sleep").status, "cancelled")
        self.assertFalse((self.cwd / "invocation.json").exists())

    def test_timeout_kills_process_tree(self):
        result = self.runner(timeout_seconds=1.5).run("sleep")
        self.assertEqual(result.status, "timeout", result.stderr)
        self.assertLess(result.duration, 8)
        self.assertIsNotNone(result.thread_id)
        self._check_processes_ended(list(map(int, result.thread_id.split("."))))
        self.invocation()

    def test_danger_full_access_uses_bypass_flag_on_exec_and_resume(self):
        first = self.runner(sandbox="danger-full-access").run("hello")
        self.assertEqual(first.status, "ok", first.stderr)
        first_args = self.invocation()["args"]
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", first_args)
        self.assertNotIn("-s", first_args)

        resumed = self.runner(sandbox="danger-full-access").run("next", thread_id="thread-42")
        self.assertEqual(resumed.status, "ok", resumed.stderr)
        resumed_args = self.invocation()["args"]
        self.assertEqual(resumed_args[:2], ["exec", "resume"])
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", resumed_args)
        self.assertFalse(any(arg.startswith("sandbox_mode=") for arg in resumed_args))
