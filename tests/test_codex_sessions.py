import contextlib
import http.client
import io
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from bridge.cli import main
from bridge.codex_sessions import (
    _MAX_LINE, build_full_transcript, build_handoff_context, get_codex_session, list_codex_sessions,
    list_recent_workspaces, resolve_codex_home,
)
from bridge.server import create_server
from bridge.state import BridgeState
from test_codex_runner import make_fake_codex


FIRST = "abcd1234-one"
SECOND = "abcd1234-two"


def message(role, text):
    return {"type": "response_item", "payload": {
        "type": "message", "role": role, "content": [{"type": "input_text", "text": text}],
    }}


class SessionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="gcb-sessions-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "Codex history #1"
        self.home.mkdir()
        self.cwd = self.root / "selected project"
        self.other = self.root / "different project"
        self.cwd.mkdir()
        self.other.mkdir()

    def write_rollout(self, identifier, events=(), *, cwd=None, archived=False, source="cli"):
        folder = "archived_sessions" if archived else "sessions/2026/12/05"
        path = self.home / folder / f"rollout-{identifier}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        metadata = {"type": "session_meta", "payload": {"id": identifier, "cwd": str(cwd or self.cwd), "source": source}}
        context = {"type": "turn_context", "payload": {"model": "fixture", "sandbox_policy": {"type": "read-only"}}}
        path.write_text("\n".join(json.dumps(event) for event in [metadata, context, *events]) + "\n", encoding="utf-8")
        return path

    def write_db(self, rows, name="state_5.sqlite"):
        with contextlib.closing(sqlite3.connect(self.home / name)) as db, db:
            db.execute("""CREATE TABLE threads (
                id, rollout_path, cwd, updated_at, updated_at_ms, name, title, first_user_message,
                preview, git_branch, sandbox_policy, source, thread_source, archived
            )""")
            for row in rows:
                db.execute("""INSERT INTO threads VALUES (
                    :id, :rollout_path, :cwd, :updated_at, :updated_at_ms, :name, :title, :first_user_message,
                    :preview, :git_branch, :sandbox_policy, :source, :thread_source, :archived
                )""", {"rollout_path": "", "cwd": str(self.cwd), "updated_at": 0, "updated_at_ms": None,
                       "name": "", "title": "", "first_user_message": "", "preview": "", "git_branch": "main",
                       "sandbox_policy": "read-only", "source": "cli", "thread_source": "", "archived": 0, **row})

    def test_database_selection_search_and_prefix(self):
        self.write_db([{"id": "wrong-db"}], "state_2.sqlite")
        self.write_db([
            {"id": FIRST, "name": "Experiment Alpha", "title": "not preferred", "git_branch": "dev",
             "preview": "Verify sampling", "updated_at": "2026-11-01T12:00:00+02:00"},
            {"id": SECOND, "first_user_message": "Second project\nwith more detail", "cwd": str(self.other),
             "updated_at": 0, "updated_at_ms": 1_800_000_000_000},
            {"id": "archived", "archived": 1}, {"id": "agent-a", "thread_source": "subagent"},
            {"id": "agent-b", "source": '{"subagent":"review"}'}, {"id": "--invalid"},
        ], "state_10.sqlite")
        with patch.dict(os.environ, {"CODEX_HOME": str(self.home)}):
            self.assertEqual(resolve_codex_home(), self.home)
            sessions = list_codex_sessions()
        self.assertEqual([row["id"] for row in sessions], [SECOND, FIRST])
        self.assertEqual(sessions[1]["updated_at"], "2026-11-01T10:00:00Z")
        self.assertEqual(sessions[0]["title"], "Second project")
        self.assertEqual(list_codex_sessions(self.home, limit=1)[0]["id"], SECOND)
        for term in ("ALPHA", "SAMPLING", "DEV", "selected project", FIRST.upper()):
            self.assertEqual([row["id"] for row in list_codex_sessions(self.home, query=term)], [FIRST])
        self.assertEqual(len(list_codex_sessions(self.home, include_archived=True, include_subagents=True)), 5)
        self.assertEqual(list_codex_sessions(self.home, cwd_filter=self.other)[0]["id"], SECOND)
        self.assertEqual(get_codex_session(FIRST[:-1], self.home)["id"], FIRST)
        with self.assertRaisesRegex(ValueError, "longer prefix"):
            get_codex_session("abcd1234", self.home)

    def test_file_fallback_and_partial_sqlite_schema(self):
        (self.home / "state_5.sqlite").write_text("broken database", encoding="utf-8")
        rollout = self.write_rollout(FIRST, [message("user", "First request")])
        self.write_rollout("archived", archived=True)
        self.write_rollout("worker", source={"subagent": "review"})
        (self.home / "session_index.jsonl").write_text(
            json.dumps({"id": FIRST, "thread_name": "Indexed name", "updated_at": "2026-11-01T12:00:00Z"}) + "\ninvalid",
            encoding="utf-8",
        )
        self.assertEqual([row["id"] for row in list_codex_sessions(self.home)], [FIRST])
        self.assertEqual(len(list_codex_sessions(self.home, include_archived=True, include_subagents=True)), 3)
        session = get_codex_session(FIRST, self.home)
        self.assertEqual((session["title"], session["cwd"], session["rollout_path"]),
                         ("Indexed name", str(self.cwd), str(rollout)))
        self.assertEqual(session["model"], "fixture")
        with contextlib.closing(sqlite3.connect(self.home / "state_9.sqlite")) as db, db:
            db.execute("CREATE TABLE threads (id, cwd, rollout_path)")
            db.execute("INSERT INTO threads VALUES (?, ?, ?)", (FIRST, str(self.cwd), str(rollout)))
        self.assertEqual(get_codex_session(FIRST, self.home)["sandbox_policy"], {"type": "read-only"})

    def test_handoff_keeps_goal_and_recent_progress_with_strict_budget(self):
        events = [message("developer", "private developer text"), message("system", "private system text"),
                  message("user", "<environment_context>noise</environment_context>"),
                  message("user", "<AGENTS.md>hidden instructions</AGENTS.md>\nOriginal objective"),
                  message("assistant", "Initial plan")]
        events += [{"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "duplicate fallback"}}]
        for i in range(45):
            events.append(message("user", f"Intermediate {i} " + "x" * 600))
            events.append(message("assistant", f"Progress {i} " + "y" * 600))
        events += [message("user", "Latest request"),
                   {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "Final result"}},
                   {"type": "response_item", "payload": {"type": "function_call", "name": "exec_command",
                                                        "arguments": '{"cmd":"pytest --secret flag"}'}}]
        path = self.write_rollout(FIRST, events)
        self.write_db([{"id": FIRST, "rollout_path": str(path), "title": "Research"}])
        data = build_handoff_context(FIRST, self.home, lang="en", max_chars=1600)
        prompt = data["handoff_prompt"]
        for wanted in ("Original objective", "Initial plan", "Latest request", "Final result", "Middle conversation omitted",
                       "exec_command", "pytest", "[GCB:DONE]", str(self.cwd)):
            self.assertIn(wanted, prompt)
        for forbidden in ("private developer", "private system", "noise", "hidden instructions", "duplicate fallback", "--secret"):
            self.assertNotIn(forbidden, prompt)
        self.assertEqual(data["message_count"], 94)
        self.assertLess(data["turns_included"], data["message_count"])
        self.assertTrue(data["truncated"])
        self.assertLessEqual(len(prompt), 1600)
        for limit in (1, 17, 100, 250, 500):
            self.assertLessEqual(len(build_handoff_context(FIRST, self.home, max_chars=limit)["handoff_prompt"]), limit)

    def test_missing_and_unvalidated_rollout_fall_back_to_metadata(self):
        self.write_db([{"id": FIRST, "title": "Local title", "first_user_message": "Research objective",
                        "rollout_path": str(self.home / "missing.jsonl")}])
        handoff = build_handoff_context(FIRST, self.home, include_bootstrap=False)
        self.assertFalse(handoff["session"]["rollout_available"])
        self.assertEqual(handoff["message_count"], 0)
        self.assertEqual(handoff["turns_included"], 0)
        self.assertIn("Research objective", handoff["handoff_prompt"])
        self.assertNotIn("[GCB:DONE]", handoff["handoff_prompt"])

    def test_full_transcript_reads_all_turns_and_cleans_rollout(self):
        events = [
            message("system", "private system"), message("developer", "private developer"),
            message("user", "<environment_context>hidden env</environment_context>\n"
                    "<AGENTS.md>hidden agents</AGENTS.md>\n<instructions>hidden rules</instructions>\n原始目标"),
            message("assistant", "Initial plan"),
            {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "duplicate fallback"}},
        ]
        events += [message("user" if i % 2 == 0 else "assistant", f"中间轮次 {i}") for i in range(80)]
        events += [
            {"type": "event_msg", "payload": {"type": "turn_started"}},
            {"type": "event_msg", "payload": {"type": "turn_complete", "last_agent_message": "Fallback conclusion"}},
            *[{"type": "response_item", "payload": {"type": "function_call", "name": "exec_command",
                                                   "arguments": '{"cmd":"pytest --secret flag"}'}}] * 2,
        ]
        path = self.write_rollout(FIRST, events)
        with path.open("ab") as handle:
            handle.write(b'{invalid\n' + b"x" * (_MAX_LINE + 1) + b"\n")
            handle.write(json.dumps(message("user", "After broken records")).encode() + b"\n")
        data = build_full_transcript(FIRST, self.home)
        content = data["content"]
        self.assertEqual(data["message_count"], 84)
        self.assertIn("### Turn 1 · 用户\n\n原始目标", content)
        self.assertIn("### Turn 43 · 用户\n\n中间轮次 40", content)
        self.assertIn("### Turn 83 · Codex\n\nFallback conclusion", content)
        self.assertIn("### Turn 84 · 用户\n\nAfter broken records", content)
        self.assertIn("工具痕迹 (2)", content)
        self.assertEqual(content.count("exec_command · pytest"), 1)
        for forbidden in ("private system", "private developer", "hidden ", "duplicate fallback", "--secret"):
            self.assertNotIn(forbidden, content)
        self.assertTrue(data["truncated"], "Oversized records are skipped and reported")
        self.assertEqual(data["bytes"], len(content.encode("utf-8")))
        self.assertEqual(data["chars"], len(content))
        self.assertEqual(data["filename"], "codex-session-abcd1234-one.md")
        self.assertEqual(data["mime_type"], "text/markdown")
        self.assertIn(data["filename"], data["attachment_prompt"])
        self.assertIn("@codex", data["attachment_prompt"])
        self.assertIn(content, data["inline_prompt"])
        self.assertIn("[GCB:DONE]", data["inline_prompt"])

    def test_full_transcript_byte_limit_keeps_both_ends_and_unicode(self):
        path = self.write_rollout(FIRST, [
            message("user", "Beginning"), message("assistant", "一" * 30_000),
            message("user", "Removed middle"), message("assistant", "🐍" * 10_000 + "Final note"),
        ])
        self.assertTrue(path.is_file())
        full = build_full_transcript(FIRST, self.home, lang="en")
        self.assertFalse(full["truncated"])
        self.assertIn("一" * 30_000, full["content"])
        self.assertIn("full session history is attached", full["attachment_prompt"])
        self.assertIsNone(full["inline_prompt"])
        limited = build_full_transcript(FIRST, self.home, lang="en", max_bytes=16_385, include_bootstrap=False)
        self.assertTrue(limited["truncated"])
        self.assertEqual(limited["message_count"], 4)
        self.assertLessEqual(limited["bytes"], 16_385)
        self.assertIn("Beginning", limited["content"])
        self.assertIn("Transcript truncated", limited["content"])
        self.assertTrue(limited["content"].endswith("Final note\n\n"))
        self.assertNotIn("Removed middle", limited["content"])
        self.assertNotIn("[GCB:DONE]", limited["attachment_prompt"])
        for limit in (1, 16, 100):
            self.assertLessEqual(build_full_transcript(FIRST, self.home, max_bytes=limit)["bytes"], limit)

    def test_full_transcript_falls_back_when_rollout_is_unavailable(self):
        path = self.write_rollout(FIRST)
        self.write_db([{"id": FIRST, "first_user_message": "<instructions>hidden</instructions>Original",
                        "rollout_path": str(path)}])
        with patch("bridge.codex_sessions._conversation_entries", side_effect=PermissionError):
            unavailable = build_full_transcript(FIRST, self.home)
        path.unlink()
        for data in (unavailable, build_full_transcript(FIRST, self.home)):
            self.assertFalse(data["rollout_available"])
            self.assertFalse(data["session"]["rollout_available"])
            self.assertIn("### Turn 1 · 用户\n\nOriginal", data["content"])
            self.assertNotIn("hidden", data["content"])

    def test_recent_workspaces_are_unique_sorted_and_scoped(self):
        self.write_db([
            {"id": FIRST, "updated_at": 60, "git_branch": "old"},
            {"id": SECOND, "cwd": str(self.other), "updated_at": 80, "git_branch": "other"},
            {"id": "latest", "cwd": str(self.cwd / ".." / self.cwd.name), "updated_at": 90, "git_branch": "latest"},
            {"id": "missing", "cwd": str(self.root / "missing"), "updated_at": 120},
        ])
        rows = list_recent_workspaces(self.home)
        self.assertEqual(rows, [
            {"cwd": str(self.cwd), "git_branch": "latest", "last_used_at": "1970-01-01T00:01:30Z"},
            {"cwd": str(self.other), "git_branch": "other", "last_used_at": "1970-01-01T00:01:20Z"},
        ])
        self.assertEqual(list_recent_workspaces(self.home, limit=1), rows[:1])
        self.assertEqual(list_recent_workspaces(self.home, cwd_filter=self.other), rows[1:])

    def serve(self, cwd=None, sandbox="danger-full-access"):
        state = BridgeState(cwd, str(make_fake_codex(self.root)), token="TEST", sandbox=sandbox, codex_home=self.home)
        server = create_server(state, port=0)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()

        def close():
            server.shutdown()
            server.server_close()
            thread.join(3)
            self.assertFalse(thread.is_alive())

        self.addCleanup(close)
        return server, state

    def request(self, server, method, path, payload=None, token="TEST", origin=None):
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if origin is not None:
            headers["Origin"] = origin
        try:
            connection.request(method, path, json.dumps(payload) if payload is not None else None, headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_unbound_api_attach_event_handoff_and_real_resume_arguments(self):
        path = self.write_rollout(FIRST, [message("user", "Analyze the experiment")])
        self.write_db([{"id": FIRST, "rollout_path": str(path), "sandbox_policy": '{"type":"managed"}'},
                       {"id": SECOND, "cwd": str(self.root / "absent")}, {"id": "danger", "sandbox_policy": "danger-full-access"}])
        server, _ = self.serve(sandbox="workspace-write")
        request = lambda method, path, payload=None: self.request(server, method, path, payload)
        _, info = request("GET", "/api/info")
        self.assertIsNone(info["cwd"])
        self.assertFalse(info["cwd_locked"])
        self.assertEqual(info["codex_home"], str(self.home))
        self.assertEqual(self.request(server, "GET", "/api/sessions", token=None)[0], 401)
        self.assertEqual(request("GET", "/api/git/diff")[1]["diff"], "")
        self.assertEqual(request("GET", "/api/sessions?q=ONE&limit=1")[1]["sessions"][0]["id"], FIRST)
        self.assertEqual(request("POST", "/api/tasks", {"prompt": "hello"})[0], 400)
        self.assertEqual(request("POST", "/api/sessions/select", {"session_id": SECOND})[0], 400)
        self.assertEqual(request("POST", "/api/sessions/select", {"session_id": "unknown"})[0], 404)
        self.assertEqual(request("POST", "/api/sessions/select", {"session_id": "danger"})[0], 403)
        self.assertEqual(request("POST", "/api/sessions/select", {"session_id": FIRST, "cwd": str(self.other)})[0], 400)

        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        self.addCleanup(connection.close)
        connection.request("GET", "/api/events", headers={"Authorization": "Bearer TEST"})
        events = connection.getresponse()
        self.addCleanup(events.close)

        def read_event():
            name = events.readline().decode().removeprefix("event: ").strip()
            payload = json.loads(events.readline().decode().removeprefix("data: "))
            self.assertEqual(events.readline(), b"\n")
            return name, payload

        self.assertEqual(read_event()[0], "snapshot")
        code, selected = request("POST", "/api/sessions/select", {"session_id": "abcd1234-o"})
        self.assertEqual(code, 200, selected)
        self.assertEqual(selected["info"]["cwd"], str(self.cwd))
        self.assertEqual(selected["info"]["thread_id"], FIRST)
        self.assertIsNone(selected["info"]["thread_sandbox"])
        name, attachment = read_event()
        self.assertEqual(name, "session_attached")
        self.assertEqual(attachment["info"], selected["info"])
        handoff_code, handoff = request("GET", f"/api/sessions/{FIRST}/handoff?lang=en&max_chars=1000&include_bootstrap=0")
        self.assertEqual(handoff_code, 200)
        self.assertIn("Analyze the experiment", handoff["handoff_prompt"])
        self.assertEqual(request("POST", "/api/tasks", {"prompt": "override", "sandbox": "read-only"})[0], 403)
        self.assertEqual(request("POST", "/api/tasks", {"prompt": "stale", "binding_id": info["binding_id"]})[0], 409)
        self.assertEqual(request("POST", "/api/tasks", {"prompt": "Continue"})[0], 202)
        while read_event()[0] != "task_finished":
            pass
        record = json.loads((self.cwd / "invocation.json").read_text(encoding="utf-8"))
        self.assertEqual(record["args"][:2], ["exec", "resume"])
        self.assertEqual(record["args"][-2:], [FIRST, "-"])
        self.assertNotIn("-s", record["args"])
        self.assertFalse(any(arg.startswith("sandbox_mode=") for arg in record["args"]))
        self.assertEqual(record["cwd"], str(self.cwd))
        self.assertEqual(record["codex_home"], str(self.home))
        self.assertEqual(request("POST", "/api/thread/reset")[0], 200)
        _, reset = request("GET", "/api/info")
        self.assertEqual(reset["cwd"], str(self.cwd))
        self.assertIsNone(reset["active_session"])
        self.assertIsNone(reset["thread_id"])

    def test_locked_workspace_and_busy_api(self):
        self.write_db([{"id": FIRST}, {"id": SECOND, "cwd": str(self.other)}])
        server, state = self.serve(self.cwd)
        code, listing = self.request(server, "GET", "/api/sessions")
        self.assertEqual(code, 200)
        self.assertTrue(listing["cwd_locked"])
        self.assertEqual([row["id"] for row in listing["sessions"]], [FIRST])
        self.assertEqual(self.request(server, "POST", "/api/sessions/select", {"session_id": SECOND})[0], 403)
        self.assertEqual(self.request(server, "GET", f"/api/sessions/{SECOND}/handoff")[0], 403)
        self.assertEqual(self.request(server, "GET", f"/api/sessions/{SECOND}/transcript")[0], 403)
        self.assertEqual(self.request(server, "GET", "/api/workspaces")[1]["workspaces"][0]["cwd"], str(self.cwd))
        self.assertEqual(self.request(server, "GET", "/api/workspaces")[1]["cwd"], str(self.cwd))
        self.assertTrue(self.request(server, "GET", "/api/workspaces")[1]["cwd_locked"])
        self.assertEqual(self.request(server, "POST", "/api/workspace/select", {"cwd": str(self.other)})[0], 403)
        self.assertEqual(self.request(server, "POST", "/api/workspace/select", {"cwd": str(self.cwd)})[0], 200)
        self.assertEqual(self.request(server, "POST", "/api/workspace/select", {})[0], 200)
        self.assertEqual(self.request(server, "POST", "/api/workspace/pick", {})[0], 403)
        with patch.object(state, "current_task", {"task_id": "active"}):
            self.assertEqual(self.request(server, "POST", "/api/sessions/select", {"session_id": FIRST})[0], 409)
            self.assertEqual(self.request(server, "POST", "/api/workspace/select", {"cwd": str(self.cwd)})[0], 409)
            self.assertEqual(self.request(server, "POST", "/api/workspace/pick", {})[0], 409)

    def test_transcript_and_workspaces_api_validation(self):
        path = self.write_rollout(FIRST, [message("user", "New endpoint")])
        self.write_db([{"id": FIRST, "rollout_path": str(path)}, {"id": SECOND, "cwd": str(self.other)}])
        server, _ = self.serve()
        request = lambda method, path, body=None: self.request(server, method, path, body)
        endpoint = f"/api/sessions/{FIRST}/transcript"
        for path in (endpoint, "/api/workspaces", "/api/workspace/select"):
            method = "POST" if path.endswith("/select") else "GET"
            self.assertEqual(self.request(server, method, path, token=None)[0], 401)
            self.assertEqual(self.request(server, method, path, origin="https://example.org")[0], 403)
        status, data = request("GET", endpoint + "?lang=en&max_bytes=16384&include_bootstrap=0")
        self.assertEqual(status, 200)
        self.assertIn("### Turn 1 · User\n\nNew endpoint", data["content"])
        self.assertNotIn("[GCB:DONE]", data["attachment_prompt"])
        self.assertEqual(request("GET", endpoint)[0], 200)
        for query in ("lang=xx", "max_bytes=16383", "max_bytes=5000001", "max_bytes=1.5", "include_bootstrap=yes"):
            self.assertEqual(request("GET", endpoint + "?" + query)[0], 400)
        self.assertEqual(request("GET", "/api/sessions/unknown/transcript")[0], 404)
        ws_code, ws_data = request("GET", "/api/workspaces?limit=1")
        self.assertEqual(ws_code, 200)
        self.assertEqual(len(ws_data["workspaces"]), 1)
        self.assertIn(ws_data["default_cwd"], (str(self.cwd), str(self.other)))
        self.assertEqual(request("GET", "/api/workspaces?limit=51")[0], 400)
        for body in ({"cwd": " "}, {"cwd": 42}, {"cwd": "\0"}, {"cwd": str(self.root / "missing")},
                     {"cwd": str(path)}, {"cwd": str(self.cwd), "thread_id": FIRST}):
            self.assertEqual(request("POST", "/api/workspace/select", body)[0], 400)
        default_code, default_selected = request("POST", "/api/workspace/select", {})
        self.assertEqual(default_code, 200, default_selected)
        self.assertEqual(default_selected["info"]["cwd"], ws_data["default_cwd"])
        self.assertIsNone(default_selected["info"]["thread_id"])
        with patch("bridge.state.pick_workspace_directory", return_value=str(self.other)):
            pick_code, picked = request("POST", "/api/workspace/pick", {})
            self.assertEqual((pick_code, picked), (200, {"cancelled": False, "cwd": str(self.other)}))
        with patch("bridge.state.pick_workspace_directory", return_value=None):
            pick_code, picked = request("POST", "/api/workspace/pick", {"initial_dir": str(self.cwd)})
            self.assertEqual((pick_code, picked), (200, {"cancelled": True, "cwd": None}))
        from bridge.state import PickerUnavailableError
        with patch("bridge.state.pick_workspace_directory", side_effect=PickerUnavailableError("no gui")):
            self.assertEqual(request("POST", "/api/workspace/pick", {})[0], 501)
        self.assertEqual(request("POST", "/api/workspace/pick", {"extra": 1})[0], 400)

    def test_select_workspace_resets_thread_and_first_task_executes_fresh(self):
        self.write_db([{"id": FIRST}])
        server, state = self.serve()
        self.assertEqual(self.request(server, "POST", "/api/sessions/select", {"session_id": FIRST})[0], 200)
        previous = state.info()["binding_id"]
        subscriber = state.subscribe()
        self.addCleanup(state.unsubscribe, subscriber)
        code, selected = self.request(server, "POST", "/api/workspace/select",
                                      {"cwd": str(self.cwd / ".." / self.other.name)})
        self.assertEqual(code, 200, selected)
        info = selected["info"]
        self.assertEqual(info["cwd"], str(self.other))
        self.assertNotEqual(info["binding_id"], previous)
        for key in ("thread_id", "thread_sandbox", "active_session"):
            self.assertIsNone(info[key])
        self.assertEqual(subscriber.get(timeout=2), (
            "session_attached", {"info": info, "session": None, "active_session": None},
        ))
        self.assertEqual(self.request(server, "POST", "/api/tasks", {"prompt": "old", "binding_id": previous})[0], 409)
        self.assertEqual(self.request(server, "POST", "/api/tasks", {"prompt": "fresh"})[0], 202)
        deadline = time.monotonic() + 5
        while subscriber.get(timeout=max(0.1, deadline - time.monotonic()))[0] != "task_finished":
            self.assertLess(time.monotonic(), deadline)
        invocation = json.loads((self.other / "invocation.json").read_text(encoding="utf-8"))
        self.assertEqual(invocation["args"][0], "exec")
        self.assertNotIn("resume", invocation["args"])
        self.assertEqual(invocation["cwd"], str(self.other))

    def test_workspace_binding_loads_persisted_history_without_restoring_thread(self):
        paths = {str(self.cwd): self.root / "one.json", str(self.other): self.root / "two.json"}
        paths[str(self.other)].write_text(json.dumps({"thread_id": SECOND, "thread_sandbox": "read-only",
                                                     "history": [{"task_id": "old"}]}), encoding="utf-8")
        with patch("bridge.state._state_path", side_effect=paths.__getitem__):
            state = BridgeState(str(self.cwd), "fake", persist_state=True, cwd_locked=False, codex_home=self.home)
            self.addCleanup(state.shutdown)
            state.history.append({"task_id": "previous workspace"})
            with patch.dict(os.environ, {"HOME": str(self.root), "USERPROFILE": str(self.root)}):
                result = state.attach_workspace("~/" + self.other.name)
            self.assertEqual(result["info"]["cwd"], str(self.other))
            self.assertIsNone(result["info"]["thread_id"])
            self.assertEqual([task["task_id"] for task in state.tasks()["history"]], ["old"])
            persisted = json.loads(paths[str(self.other)].read_text(encoding="utf-8"))
            self.assertIsNone(persisted["thread_id"])
            self.assertEqual(persisted["history"], [{"task_id": "old"}])

    def test_cli_starts_unbound_and_accepts_session_prefix(self):
        self.write_db([{"id": FIRST}])
        with patch("bridge.cli.locate_codex_binary", return_value="fake"), patch(
            "bridge.cli.get_codex_version", return_value="fixture"
        ), patch("bridge.cli.create_server") as server, contextlib.redirect_stdout(io.StringIO()) as banner:
            self.assertEqual(main(["--codex-home", str(self.home)]), 0)
            state = server.call_args.args[0]
            self.assertIsNone(state.cwd)
            self.assertIn("side panel", banner.getvalue())
            self.assertEqual(main(["--codex-home", str(self.home), "--session", FIRST[:-1]]), 0)
            self.assertEqual(server.call_args.args[0].thread_id, FIRST)
            args = ["--codex-home", str(self.home), "--session", FIRST, "--cwd", str(self.other), "--allow-session-switch"]
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                main(args)
