from __future__ import annotations

import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from bridge.dsh_locator import get_dsh_version, locate_dsh_binary
from bridge.dsh_runner import DshRunner
from bridge.dsh_sessions import (
    build_dsh_handoff,
    build_dsh_transcript,
    get_dsh_session,
    list_dsh_sessions,
    list_recent_dsh_workspaces,
)
from bridge.server import create_server
from bridge.state import BridgeState


def make_fake_dsh(directory: Path) -> Path:
    script = directory / "fake_dsh.py"
    script.write_text(
        """
import json, os, pathlib, sys
args = sys.argv[1:]
if "--version" in args:
    print("0.2.2-fake")
    raise SystemExit(0)
prompt = sys.stdin.read()
patch_text = ""
if "--patch" in args:
    patch_file = args[args.index("--patch") + 1]
    patch_text = pathlib.Path(patch_file).read_text(encoding="utf-8")
session_id = "session-dsh-1111"
if "--session-id" in args:
    session_id = args[args.index("--session-id") + 1]
record = {"args": args, "prompt": prompt, "cwd": os.getcwd(), "dsh_home": os.environ.get("DSH_HOME"), "patch": patch_text}
pathlib.Path("dsh_invocation.json").write_text(json.dumps(record), encoding="utf-8")
print(json.dumps({"type": "session", "sessionId": session_id, "cwd": os.getcwd()}), flush=True)
print(json.dumps({"type": "status", "phase": "turn_start", "turn": 1}), flush=True)
print(json.dumps({"type": "tool_call", "callId": "call_1", "tool": "pwsh", "input": {"command": "echo hi"}}), flush=True)
print(json.dumps({"type": "tool_result", "callId": "call_1", "status": "completed", "result": "hi\\n[exit code: 0]"}), flush=True)
print(json.dumps({"type": "text", "text": "DSH finished: " + prompt.strip()}), flush=True)
print(json.dumps({"type": "status", "phase": "turn_end", "turn": 1, "reason": {"kind": "completed"}}), flush=True)
print(json.dumps({"type": "final", "sessionId": session_id, "reason": {"kind": "completed"}, "text": "DSH finished: " + prompt.strip()}), flush=True)
""".strip() + "\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        launcher = directory / "dsh.cmd"
        launcher.write_text(f'@echo off\n"{sys.executable}" "{script}" %*\n', encoding="utf-8")
    else:
        launcher = directory / "dsh"
        launcher.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        launcher.chmod(0o755)
    return launcher


class DeepSeekHarnessTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.dsh_home = self.root / ".dsh"
        self.ws = self.root / "project_dsh"
        self.ws.mkdir()
        self.fake_dsh = make_fake_dsh(self.root)

    def _write_dsh_session(self, sid: str, cwd: Path, title: str, events: list[dict], *, archived: bool = False,
                           agent_preset: str | None = None):
        ws_store = self.dsh_home / "storages"
        ws_store.mkdir(parents=True, exist_ok=True)
        ws_file = ws_store / "workspace.json"
        existing = json.loads(ws_file.read_text(encoding="utf-8")) if ws_file.exists() else {
            "global": {"archivedSessionIds": []}, "tables": {"workspaces": {}},
        }
        if archived:
            existing["global"]["archivedSessionIds"].append(sid)
        existing["tables"]["workspaces"][f"ws-{sid}"] = {
            "path": str(cwd), "title": cwd.name, "sessionIds": [sid], "updatedAt": "2026-12-05T10:00:00Z",
        }
        ws_file.write_text(json.dumps(existing), encoding="utf-8")

        proj_dir = self.dsh_home / "storages" / "session_projcache" / "sessions"
        proj_dir.mkdir(parents=True, exist_ok=True)
        rows = {
            "title": {"val": title},
            "titleInput": {"val": {"first": {"text": "Initial goal"}}},
            "permissions": {"val": {"preset": "workspace-write"}},
            "modelSelection": {"val": {"lastUsed": {"model": "deepseek-flash"}}},
            "workingDirectory": {"val": str(cwd)},
        }
        if agent_preset is not None:
            rows["agentPreset"] = {"val": agent_preset}
        (proj_dir / f"{sid}.json").write_text(json.dumps({
            "version": 7,
            "record": {
                "identity": {"cwd": str(cwd), "createdAt": 1796203076310},
                "rows": rows,
            },
        }), encoding="utf-8")

        sess_dir = self.dsh_home / "sessions" / "--ws--" / sid
        sess_dir.mkdir(parents=True, exist_ok=True)
        (sess_dir / "session.v4.jsonl").write_text(
            "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8",
        )

    def test_locator_version_and_runner_exec_and_resume(self):
        self.assertEqual(locate_dsh_binary(str(self.fake_dsh)), str(self.fake_dsh.absolute()))
        self.assertEqual(get_dsh_version(str(self.fake_dsh)), "0.2.2-fake")

        runner = DshRunner(
            str(self.fake_dsh), str(self.ws), sandbox="danger-full-access",
            model="deepseek-pro", dsh_home=str(self.dsh_home),
        )
        events = []
        result = runner.run("hello world", event_callback=lambda kind, payload: events.append((kind, payload)))
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.thread_id, "session-dsh-1111")
        self.assertEqual(result.summary, "DSH finished: hello world")
        self.assertEqual(len(result.commands), 1)
        self.assertEqual(result.commands[0]["command"], "echo hi")
        self.assertEqual(result.commands[0]["exit_code"], 0)
        inv = json.loads((self.ws / "dsh_invocation.json").read_text(encoding="utf-8"))
        self.assertIn("--permission-mode", inv["args"])
        self.assertIn("danger-full-access", inv["args"])
        self.assertIn("--approval-policy", inv["args"])
        self.assertIn("never", inv["args"])
        self.assertIn("id: credentials", inv["patch"])
        self.assertIn("disabled: false", inv["patch"])
        self.assertIn("deepseek-pro", inv["patch"])

        resumed = runner.run("next step", thread_id="session-dsh-1111")
        self.assertEqual(resumed.status, "ok")
        inv2 = json.loads((self.ws / "dsh_invocation.json").read_text(encoding="utf-8"))
        self.assertIn("--session-id", inv2["args"])
        self.assertIn("session-dsh-1111", inv2["args"])

    def test_dsh_sessions_discovery_handoff_and_full_transcript(self):
        sid = "session-aaaa-1111"
        events = [
            {"type": "session", "version": 4, "id": sid, "cwd": str(self.ws)},
            {"type": "user/message", "data": {"source": {"kind": "user"}, "content": [{"type": "text", "text": "Build feature X"}]}},
            {"type": "assistant/message", "data": {"message": {"content": [{"type": "reasoning", "text": "hidden"}, {"type": "text", "text": "Implemented X"}]}}},
            {"type": "tool/call", "data": {"name": "pwsh", "arguments": json.dumps({"command": "pytest -q"})}},
        ]
        self._write_dsh_session(sid, self.ws, "Feature X", events)
        self._write_dsh_session("session-archived-2", self.ws, "Old", [], archived=True)

        sessions = list_dsh_sessions(self.dsh_home)
        self.assertEqual([s["id"] for s in sessions], [sid])
        self.assertEqual(sessions[0]["backend"], "dsh")
        self.assertEqual(sessions[0]["model"], "deepseek-flash")
        self.assertEqual(len(list_dsh_sessions(self.dsh_home, include_archived=True)), 2)
        self.assertEqual(list_recent_dsh_workspaces(self.dsh_home)[0]["cwd"], str(self.ws))

        detail = get_dsh_session("session-aaaa", self.dsh_home)
        self.assertEqual(detail["id"], sid)
        handoff = build_dsh_handoff(detail, lang="zh", max_chars=2000)
        self.assertIn("Build feature X", handoff["handoff_prompt"])
        self.assertIn("Implemented X", handoff["handoff_prompt"])
        self.assertIn("@dsh", handoff["handoff_prompt"])
        self.assertNotIn("hidden", handoff["handoff_prompt"])

        transcript = build_dsh_transcript(detail, lang="en")
        self.assertEqual(transcript["message_count"], 2)
        self.assertTrue(transcript["filename"].startswith("dsh-"))
        self.assertIn("Build feature X", transcript["content"])
        self.assertIn("Implemented X", transcript["content"])
        self.assertIn("pwsh · pytest", transcript["content"])

    def test_server_backend_switching_and_dsh_task_execution(self):
        sid = "session-live-9999"
        self._write_dsh_session(sid, self.ws, "Live DSH", [
            {"type": "user/message", "data": {"source": {"kind": "user"}, "content": [{"type": "text", "text": "Start DSH"}]}},
        ])
        state = BridgeState(
            str(self.ws), codex_bin="fake-codex", codex_version="0.1",
            token="TEST", codex_home=self.root / ".codex",
            backend="codex", dsh_bin=str(self.fake_dsh), dsh_version="0.2.2-fake", dsh_home=self.dsh_home,
        )
        server = create_server(state, port=0)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(3)))

        def req(method, path, payload=None):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                conn.request(method, path, json.dumps(payload) if payload is not None else None,
                             {"Authorization": "Bearer TEST"})
                resp = conn.getresponse()
                return resp.status, json.loads(resp.read())
            finally:
                conn.close()

        code, info = req("GET", "/api/info")
        self.assertEqual(code, 200)
        self.assertEqual(info["backend"], "codex")
        self.assertTrue(info["backends"]["dsh"]["available"])

        code, switched = req("POST", "/api/backend/select", {"backend": "dsh"})
        self.assertEqual(code, 200, switched)
        self.assertEqual(switched["info"]["backend"], "dsh")
        self.assertEqual(req("POST", "/api/backend/select", {"backend": "unknown"})[0], 400)

        code, listing = req("GET", "/api/sessions")
        self.assertEqual(code, 200)
        self.assertEqual(listing["backend"], "dsh")
        self.assertEqual([s["id"] for s in listing["sessions"]], [sid])

        code, selected = req("POST", "/api/sessions/select", {"session_id": sid})
        self.assertEqual(code, 200, selected)
        self.assertEqual(selected["info"]["thread_id"], sid)

        sub = state.subscribe()
        self.addCleanup(state.unsubscribe, sub)
        code, accepted = req("POST", "/api/tasks", {"prompt": "check dsh"})
        self.assertEqual(code, 202, accepted)
        finished = None
        while True:
            ev_type, ev_data = sub.get(timeout=5)
            if ev_type == "task_finished":
                finished = ev_data
                break
        self.assertEqual(finished["status"], "ok")
        self.assertTrue(finished["receipt"].startswith("[DeepSeek Harness Receipt | status: ok"))
        self.assertIn("@dsh", finished["receipt"])
        self.assertIn("DSH finished: check dsh", finished["receipt"])

        desktop_sid = "session-desktop-std"
        self._write_dsh_session(desktop_sid, self.ws, "Desktop Std", [
            {"type": "user/message", "data": {"source": {"kind": "user"}, "content": [{"type": "text", "text": "From desktop"}]}},
        ], agent_preset="standard")
        code, desktop_sel = req("POST", "/api/sessions/select", {"session_id": desktop_sid})
        self.assertEqual(code, 200, desktop_sel)
        self.assertIsNone(desktop_sel["info"]["thread_id"])
        self.assertEqual(desktop_sel["info"]["active_session"]["id"], desktop_sid)
        self.assertFalse(desktop_sel["info"]["active_session"]["headless_resumable"])
        self.assertEqual(req("GET", f"/api/sessions/{desktop_sid}/transcript")[0], 200)


if __name__ == "__main__":
    unittest.main()
