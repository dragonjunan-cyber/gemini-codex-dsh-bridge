import hashlib
import http.client
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from bridge import __version__ as BRIDGE_VERSION
from bridge.codex_runner import RunResult
from bridge.server import BridgeRequestHandler, create_server
from bridge.state import MAX_TASK_LOG_BYTES, BridgeState


TOKEN = "TEST1234"
THREAD_ID = "thread-12345678"


class MockRunner:
    def __init__(self, **options):
        self.options = options
        self.release = threading.Event()
        self.started = threading.Event()
        self.cancelled = False
        self.arguments = None

    def run(self, prompt, thread_id=None, new_thread=False, event_callback=None):
        self.arguments = (prompt, thread_id, new_thread)
        thread_id = thread_id or THREAD_ID
        event_callback("thread_id", {"thread_id": thread_id})
        event_callback("task_log", {"stream": "stdout", "message": "fake log"})
        event_callback("task_progress", {"type": "turn.started", "message": "fake progress"})
        if prompt == "large logs":
            for index in range(20):
                event_callback("task_log", {"message": str(index) + "x" * 30_000})
        self.started.set()
        if not self.release.wait(10):
            raise RuntimeError("test failed to release mock Codex")
        return RunResult(status="cancelled" if self.cancelled else "ok", exit_code=-1 if self.cancelled else 0,
                         thread_id=thread_id, summary="Fake Codex finished", usage={"output_tokens": 3})

    def cancel(self):
        if self.cancelled or self.release.is_set():
            return False
        self.cancelled = True
        self.release.set()
        return True


class ServerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cwd = str(Path(directory.name).resolve())
        self.runners = []

        def runner_factory(**options):
            runner = MockRunner(**options)
            self.runners.append(runner)
            return runner

        self.state = BridgeState(self.cwd, "fake-codex", codex_version="fake 1.0", token=TOKEN,
                                 runner_factory=runner_factory)
        self.server = create_server(self.state, port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02})
        self.thread.start()
        self.addCleanup(self.stop_server)

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3)
        self.assertFalse(self.thread.is_alive())

    def connect(self):
        return http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)

    def request(self, method, path, body=None, *, token=TOKEN, origin=None):
        connection = self.connect()
        headers = {}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        if origin is not None:
            headers["Origin"] = origin
        if body is not None:
            body = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            content = response.read()
            return response.status, json.loads(content) if content else None, response.headers
        finally:
            connection.close()

    def open_sse(self, with_query=True):
        connection = self.connect()
        self.addCleanup(connection.close)
        if with_query:
            connection.request("GET", f"/api/events?token={TOKEN}")
        else:
            connection.request("GET", "/api/events", headers={"Authorization": f"Bearer {TOKEN}"})
        response = connection.getresponse()
        self.addCleanup(response.close)
        self.assertEqual(response.status, 200)
        self.assertTrue(response.getheader("Content-Type").startswith("text/event-stream"))
        self.assertIn("no-store", response.getheader("Cache-Control"))
        return response

    def read_event(self, response):
        name = response.readline().decode("utf-8").strip()
        self.assertTrue(name.startswith("event: "), name)
        data = response.readline().decode("utf-8").strip()
        self.assertTrue(data.startswith("data: "), data)
        self.assertEqual(response.readline(), b"\n")
        return name[7:], json.loads(data[6:])

    def test_health_info_and_git_diff(self):
        status, health, _ = self.request("GET", "/api/health", token=None)
        self.assertEqual((status, health), (200, {"ok": True, "version": BRIDGE_VERSION, "busy": False}))
        status, info, _ = self.request("GET", "/api/info")
        self.assertEqual(status, 200)
        self.assertEqual(info["cwd"], self.cwd)
        self.assertTrue(info["cwd_locked"])
        self.assertIsNone(info["active_session"])
        self.assertEqual(info["codex_version"], "fake 1.0")
        self.assertEqual(info["defaults"]["timeout_seconds"], 1200)
        self.assertEqual(info["defaults"]["sandbox"], "danger-full-access")
        self.assertFalse(info["is_git_repo"])
        status, git, _ = self.request("GET", "/api/git/diff")
        self.assertEqual(status, 200)
        self.assertEqual(git["diff"], "")

    def test_token_origin_and_preflight(self):
        self.assertEqual(self.request("GET", "/api/info", token=None)[0], 401)
        self.assertEqual(self.request("POST", "/api/thread/reset", token="wrong")[0], 401)
        self.assertEqual(self.request("GET", f"/api/info?token={TOKEN}", token=None)[0], 401)
        self.assertEqual(self.request("GET", "/api/events?token=wrong", token=None)[0], 401)
        self.assertEqual(self.request("GET", "/api/health", token=None, origin="https://evil.com")[0], 403)
        self.assertEqual(self.request("GET", "/api/info", origin="http://localhost:8765.evil.com")[0], 403)
        self.assertEqual(self.request("GET", "/api/info", origin="http://localhost:8765@evil.com")[0], 403)
        self.assertEqual(self.request("GET", "/api/health", token=None, origin="null")[0], 403)
        self.assertEqual(self.request("OPTIONS", "/api/tasks", token=None, origin="null")[0], 403)
        for origin in ("chrome-extension://abc", "edge-extension://abc", "moz-extension://abc-123",
                       "http://localhost:1234", "http://127.0.0.1:8765"):
            with self.subTest(origin=origin):
                status, _, headers = self.request("GET", "/api/info", origin=origin)
                self.assertEqual(status, 200)
                self.assertEqual(headers["Access-Control-Allow-Origin"], origin)
        status, body, headers = self.request("OPTIONS", "/api/tasks", token=None, origin="chrome-extension://abc")
        self.assertEqual((status, body), (204, None))
        self.assertIn("Authorization", headers["Access-Control-Allow-Headers"])

    def test_task_submission_sse_detail_and_history(self):
        response = self.open_sse()
        event, snapshot = self.read_event(response)
        self.assertEqual(event, "snapshot")
        self.assertFalse(snapshot["busy"])
        status, submitted, _ = self.request("POST", "/api/tasks", {"prompt": "Hello 中文", "new_thread": True,
                                                                   "model": "test", "max_receipt_chars": 800,
                                                                   "effort": "low", "source": "unittest"})
        self.assertEqual(status, 202)
        task_id = submitted["task_id"]
        self.assertEqual(submitted["status"], "running")
        self.assertEqual(submitted["task"]["source"], "unittest")
        self.assertEqual(self.runners[0].options["model"], "test")
        self.assertEqual(self.runners[0].options["effort"], "low")
        for name in ("task_started", "thread_updated", "task_log", "task_progress"):
            event, data = self.read_event(response)
            self.assertEqual(event, name)
            self.assertEqual(data["task_id"], task_id)
        self.assertEqual(self.runners[0].arguments, ("Hello 中文", None, True))
        self.runners[0].release.set()
        event, finished = self.read_event(response)
        self.assertEqual(event, "task_finished")
        self.assertEqual(finished["status"], "ok")
        self.assertIn("Fake Codex finished", finished["receipt"])
        status, task, _ = self.request("GET", f"/api/tasks/{task_id}")
        self.assertEqual(status, 200)
        self.assertEqual(task["usage"], {"output_tokens": 3})
        self.assertEqual(task["thread_id"], THREAD_ID)
        self.assertIn("fake log", [log["message"] for log in task["logs"]])
        self.assertIsNotNone(task["finished_at"])
        self.assertLessEqual(len(task["receipt"]), 800)
        listing = self.request("GET", "/api/tasks")[1]
        self.assertIsNone(listing["current_task"])
        self.assertEqual(listing["history"][0]["receipt"], task["receipt"])
        self.assertEqual(listing["history"][0]["task_id"], task_id)
        for field in ("logs", "stderr", "git_before", "git_after", "git_changes"):
            self.assertNotIn(field, listing["history"][0])
        self.assertEqual(self.request("GET", "/api/tasks/missing")[0], 404)
        self.assertFalse((Path(self.cwd) / ".gcb-state.json").exists())

        self.assertEqual(self.request("POST", "/api/tasks", {"prompt": "follow up"})[0], 202)
        self.assertTrue(self.runners[1].started.wait(3))
        self.assertEqual(self.runners[1].arguments, ("follow up", THREAD_ID, False))
        self.runners[1].release.set()

    def test_conflicts_cancel_and_reset_thread(self):
        response = self.open_sse(with_query=False)
        self.assertEqual(self.read_event(response)[0], "snapshot")
        status, task, _ = self.request("POST", "/api/tasks", {"prompt": "hold"})
        self.assertEqual(status, 202)
        self.assertTrue(self.runners[0].started.wait(3))
        self.assertTrue(self.request("GET", "/api/health", token=None)[1]["busy"])
        self.assertEqual(self.request("POST", "/api/tasks", {"prompt": "conflict"})[0], 409)
        self.assertEqual(self.request("POST", "/api/thread/reset")[0], 409)
        self.assertEqual(self.request("POST", "/api/tasks/cancel")[1], {"cancelled": True, "task_id": task["task_id"]})
        for name in ("task_started", "thread_updated", "task_log", "task_progress", "task_finished"):
            event, result = self.read_event(response)
            self.assertEqual(event, name)
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(self.request("POST", "/api/tasks/cancel")[1], {"cancelled": False, "task_id": None})
        self.assertEqual(self.request("POST", "/api/thread/reset")[0], 200)
        self.assertEqual(self.read_event(response), ("thread_reset", {"thread_id": None}))
        self.assertIsNone(self.request("GET", "/api/info")[1]["thread_id"])

    def test_invalid_tasks_and_heartbeat(self):
        for body in ({}, {"prompt": " "}, {"prompt": "x", "new_thread": "true"},
                     {"prompt": "x", "max_receipt_chars": 799}, {"prompt": "x", "sandbox": "invalid"}):
            self.assertEqual(self.request("POST", "/api/tasks", body)[0], 400)
        with patch("bridge.server.SSE_HEARTBEAT_SECONDS", 0.05):
            response = self.open_sse()
            self.assertEqual(self.read_event(response)[0], "snapshot")
            self.assertEqual(response.readline(), b": ping\n")
            self.assertEqual(response.readline(), b"\n")
            response.close()

    def test_sandbox_ceiling_and_resume_policy(self):
        self.state.sandbox = "workspace-write"
        response = self.open_sse(with_query=False)
        self.assertEqual(self.read_event(response)[0], "snapshot")
        status, error, _ = self.request("POST", "/api/tasks", {"prompt": "escalate", "sandbox": "danger-full-access"})
        self.assertEqual(status, 403)
        self.assertIn("ceiling", error["error"])
        self.assertEqual(self.runners, [])

        def submit_and_finish(options):
            status, result, _ = self.request("POST", "/api/tasks", {"prompt": "use sandbox", **options})
            self.assertEqual(status, 202, result)
            runner = self.runners[-1]
            self.assertTrue(runner.started.wait(3))
            runner.release.set()
            while self.read_event(response)[0] != "task_finished":
                pass
            return runner

        reader = submit_and_finish({"sandbox": "read-only"})
        self.assertEqual(reader.options["sandbox"], "read-only")
        self.assertEqual(self.request("GET", "/api/info")[1]["thread_sandbox"], "read-only")
        status, error, _ = self.request("POST", "/api/tasks", {"prompt": "different", "sandbox": "workspace-write"})
        self.assertEqual(status, 403)
        self.assertIn("new_thread", error["error"])
        default_resume = submit_and_finish({})
        self.assertEqual(default_resume.options["sandbox"], "read-only")
        self.assertEqual(default_resume.arguments[1], THREAD_ID)
        self.assertEqual(submit_and_finish({"sandbox": "read-only"}).options["sandbox"], "read-only")
        fresh = submit_and_finish({"sandbox": "workspace-write", "new_thread": True})
        self.assertEqual(fresh.options["sandbox"], "workspace-write")
        self.assertEqual(fresh.arguments[1:], (None, True))
        status = self.request("POST", "/api/tasks", {"prompt": "lower", "sandbox": "read-only"})[0]
        self.assertEqual(status, 403)

    def test_conditional_cancel_leaves_the_replacement_task_running(self):
        response = self.open_sse(with_query=False)
        self.assertEqual(self.read_event(response)[0], "snapshot")
        first = self.request("POST", "/api/tasks", {"prompt": "first"})[1]["task_id"]
        self.runners[0].release.set()
        while self.read_event(response)[0] != "task_finished":
            pass
        second = self.request("POST", "/api/tasks", {"prompt": "replacement"})[1]["task_id"]
        endpoint = "/api/tasks/cancel"
        self.assertEqual(self.request("POST", endpoint, {"task_id": None})[0], 400)
        self.assertEqual(self.request("POST", endpoint, {"taskId": second})[0], 400)
        self.assertEqual(self.request("POST", endpoint, {"task_id": first})[1], {"cancelled": False, "task_id": second})
        self.assertFalse(self.runners[1].cancelled)
        self.assertEqual(self.request("POST", endpoint, {"task_id": second})[1], {"cancelled": True, "task_id": second})

    def test_sse_overflow_disconnects_and_reconnects_with_snapshot(self):
        blocked = threading.Event()
        release = threading.Event()
        original = BridgeRequestHandler._sse_write

        def delayed(handler, event, data):
            if event == "test_blocked":
                blocked.set()
                release.wait(4)
            original(handler, event, data)

        with patch.object(BridgeRequestHandler, "_sse_write", delayed):
            response = self.open_sse(with_query=False)
            self.assertEqual(self.read_event(response)[0], "snapshot")
            self.state.publish("test_blocked", {})
            try:
                self.assertTrue(blocked.wait(3))
                for index in range(300):
                    self.state.publish("task_progress", {"index": index})
            finally:
                release.set()
            self.assertEqual(self.read_event(response)[0], "test_blocked")
            self.assertEqual(response.readline(), b"")
            event, snapshot = self.read_event(self.open_sse(with_query=False))
            self.assertEqual(event, "snapshot")
            self.assertFalse(snapshot["busy"])

    def test_log_retention_bounds_bytes_and_marks_truncation_once(self):
        subscriber = self.state.subscribe()
        task_id = self.request("POST", "/api/tasks", {"prompt": "large logs"})[1]["task_id"]
        self.runners[0].release.set()
        while subscriber.get(timeout=3)[0] != "task_finished":
            pass
        logs = self.request("GET", f"/api/tasks/{task_id}")[1]["logs"]
        self.assertLessEqual(len(json.dumps(logs, ensure_ascii=True, separators=(",", ":")).encode()), MAX_TASK_LOG_BYTES)
        self.assertEqual(sum("Task logs truncated" in log["message"] for log in logs), 1)
        self.assertIn("Task logs truncated", logs[-1]["message"])

    def test_shutdown_cancels_running_task(self):
        status, submitted, _ = self.request("POST", "/api/tasks", {"prompt": "hold until shutdown"})
        self.assertEqual(status, 202)
        self.assertTrue(self.runners[0].started.wait(3))
        self.stop_server()
        self.assertTrue(self.runners[0].cancelled)
        self.assertFalse(self.state.busy)
        self.assertEqual(self.state.task(submitted["task_id"])["status"], "cancelled")

    def test_state_persistence_outside_workspace_and_thread_validation(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        home_patch = patch.object(Path, "home", return_value=Path(home.name))
        home_patch.start()
        self.addCleanup(home_patch.stop)
        digest = hashlib.sha256(os.fsencode(os.path.abspath(self.cwd))).hexdigest()[:16]
        state_file = Path(home.name) / ".gemini-codex-bridge" / f"state-{digest}.json"
        workspace_file = Path(self.cwd) / ".gcb-state.json"
        workspace_file.write_text(json.dumps({"thread_id": "legacy", "thread_sandbox": "workspace-write",
                                             "history": []}), encoding="utf-8")
        runner = MockRunner()
        runner.release.set()
        persistent = BridgeState(self.cwd, "fake", persist_state=True, runner_factory=lambda **options: runner)
        self.assertIsNone(persistent.thread_id)
        self.addCleanup(persistent.shutdown)
        subscriber = persistent.subscribe()
        task_id = persistent.start_task("persist me", sandbox="read-only")["task_id"]
        while subscriber.get(timeout=3)[0] != "task_finished":
            pass
        restored = BridgeState(self.cwd, "fake", persist_state=True)
        saved = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertEqual(restored.thread_id, THREAD_ID)
        self.assertEqual(restored.thread_sandbox, "read-only")
        self.assertEqual(saved["thread_sandbox"], "read-only")
        self.assertEqual(restored.task(task_id)["status"], "ok")
        restored.reset_thread()
        self.assertIsNone(BridgeState(self.cwd, "fake", persist_state=True).thread_id)
        self.assertEqual(json.loads(workspace_file.read_text(encoding="utf-8"))["thread_id"], "legacy")
        self.assertFalse(list(state_file.parent.glob("*.tmp")))

        for invalid in ("--option", "bad/path", "bad id", "x" * 129, 123):
            with self.subTest(invalid=invalid):
                state_file.write_text(json.dumps({**saved, "thread_id": invalid}), encoding="utf-8")
                self.assertIsNone(BridgeState(self.cwd, "fake", persist_state=True).thread_id)

        state_file.write_text(json.dumps({**saved, "thread_sandbox": "danger-full-access"}), encoding="utf-8")
        restored = BridgeState(self.cwd, "fake", sandbox="workspace-write", persist_state=True)
        with self.assertRaisesRegex(ValueError, "exceeds the Bridge ceiling"):
            restored.start_task("unsafe resume")
        with self.assertRaisesRegex(ValueError, "outside the Bridge workspace"):
            BridgeState(home.name, "fake", persist_state=True)
