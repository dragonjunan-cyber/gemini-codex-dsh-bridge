from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path

from bridge.codex_runner import RunResult
from bridge.codex_sessions import build_full_transcript
from bridge.receipt import format_receipt
from bridge.server import create_server
from bridge.state import BridgeState
from bridge.workspace_snapshot import (
    build_task_artifacts,
    build_workspace_context,
    capture_workspace_snapshot,
    collect_workspace_attachments,
    diff_workspace_snapshots,
)


class WorkspaceArtifactsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="gcb-ws-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.ws = self.root / "workspace"
        self.ws.mkdir()

    def test_snapshot_diff_and_artifact_bundle_in_non_git_workspace(self):
        (self.ws / "existing.py").write_text("x = 1\n", encoding="utf-8")
        (self.ws / "old.txt").write_text("bye\n", encoding="utf-8")
        (self.ws / "__pycache__").mkdir()
        (self.ws / "__pycache__" / "ignored.pyc").write_bytes(b"\x00\x01")

        before = capture_workspace_snapshot(str(self.ws))
        self.assertIn("existing.py", before)
        self.assertNotIn("__pycache__/ignored.pyc", before)

        (self.ws / "existing.py").write_text("x = 2\ny = 3\n", encoding="utf-8")
        (self.ws / "created.py").write_text("def hello():\n    return 'world'\n", encoding="utf-8")
        (self.ws / "image.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00")
        (self.ws / "old.txt").unlink()

        after = capture_workspace_snapshot(str(self.ws))
        changes = diff_workspace_snapshots(before, after, cwd=str(self.ws))
        self.assertEqual(changes["created"], ["created.py", "image.png"])
        self.assertEqual(changes["modified"], ["existing.py"])
        self.assertEqual(changes["deleted"], ["old.txt"])

        artifacts = build_task_artifacts(str(self.ws), changes, task_id="abcdef123456", backend="codex")
        self.assertIsNotNone(artifacts)
        self.assertEqual(artifacts["filename"], "codex-artifacts-abcdef12.md")
        self.assertIn("## [Created] `created.py`", artifacts["content"])
        self.assertIn("return 'world'", artifacts["content"])
        self.assertIn("## [Modified] `existing.py`", artifacts["content"])
        self.assertIn("y = 3", artifacts["content"])
        self.assertIn("## [Deleted]", artifacts["content"])
        self.assertIn("`old.txt`", artifacts["content"])
        self.assertIn("binary file", artifacts["content"])

        receipt = format_receipt(
            "ok", 1.2, 0, "thread-1234", "Done.",
            reasoning=["Checked existing.py", "Created created.py"],
            file_changes=changes,
            artifacts_filename=artifacts["filename"],
            artifacts_inline=artifacts["inline_preview"],
        )
        self.assertIn("### Reasoning", receipt)
        self.assertIn("Checked existing.py", receipt)
        self.assertIn("### Files Changed & Created", receipt)
        self.assertIn("[Created] created.py", receipt)
        self.assertIn("[Modified] existing.py", receipt)
        self.assertIn("codex-artifacts-abcdef12.md", receipt)
        self.assertIn("检阅", receipt)

    def test_workspace_context_includes_all_when_small_and_selects_when_large(self):
        (self.ws / "README.md").write_text("# Small Project\n", encoding="utf-8")
        (self.ws / "app.py").write_text("print('hi')\n", encoding="utf-8")
        ctx_all = build_workspace_context(str(self.ws), lang="zh")
        self.assertEqual(ctx_all["mode"], "all")
        self.assertEqual(set(ctx_all["included_files"]), {"README.md", "app.py"})
        self.assertIn("工作区目录结构", ctx_all["markdown"])
        self.assertIn("已全部附带 2 个文本文件", ctx_all["markdown"])
        self.assertIn("print('hi')", ctx_all["markdown"])

        # Add 30 more files to exceed default all_files_max_count (25)
        for i in range(30):
            (self.ws / f"mod_{i:02d}.py").write_text(f"VAL = {i}\n", encoding="utf-8")
        (self.ws / "target_bug.py").write_text("BUG = True\n", encoding="utf-8")

        ctx_sel = build_workspace_context(
            str(self.ws),
            mentioned_text="Please inspect target_bug.py next",
            git_status_short=" M mod_05.py",
            lang="zh",
        )
        self.assertEqual(ctx_sel["mode"], "selected")
        self.assertIn("target_bug.py", ctx_sel["included_files"])
        self.assertIn("mod_05.py", ctx_sel["included_files"])
        self.assertIn("README.md", ctx_sel["included_files"])
        self.assertLessEqual(len(ctx_sel["included_files"]), 20)
        self.assertIn("已精选附带", ctx_sel["markdown"])

    def test_server_artifacts_endpoint_and_transcript_workspace_context(self):
        class FileCreatingRunner:
            def __init__(self, codex_bin, cwd, **kwargs):
                self.cwd = Path(cwd)

            def run(self, prompt, *, thread_id=None, new_thread=False, event_callback=None):
                (self.cwd / "report.md").write_text("# Result\nAll checks passed.\n", encoding="utf-8")
                return RunResult(
                    status="ok", exit_code=0, duration=0.5, thread_id="thread-art-1",
                    summary="Generated report.md",
                    reasoning=["Analyzed workspace and wrote report.md"],
                    file_changes=[str(self.cwd / "report.md")],
                )

            def cancel(self):
                return False

        state = BridgeState(str(self.ws), "fake-codex", codex_version="1.0", token="TOK",
                            runner_factory=FileCreatingRunner)
        server = create_server(state, port=0)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(3)))

        sub = state.subscribe()
        self.addCleanup(state.unsubscribe, sub)

        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            conn.request("POST", "/api/tasks", json.dumps({"prompt": "create report"}), {"Authorization": "Bearer TOK"})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 202)
            task_id = json.loads(resp.read())["task"]["task_id"]
        finally:
            conn.close()

        finished = None
        while True:
            ev_type, ev_data = sub.get(timeout=5)
            if ev_type == "task_finished":
                finished = ev_data
                break
        self.assertEqual(finished["status"], "ok")
        self.assertIsNotNone(finished["artifacts_meta"])
        self.assertIn("report.md", finished["artifacts_meta"]["created"])
        self.assertIn("### Reasoning", finished["receipt"])
        self.assertIn("### Files Changed & Created", finished["receipt"])
        self.assertIn("[Created] report.md", finished["receipt"])

        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            conn.request("GET", f"/api/tasks/{task_id}/artifacts", headers={"Authorization": "Bearer TOK"})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            art = json.loads(resp.read())
            self.assertIn("All checks passed.", art["content"])
        finally:
            conn.close()

        # Verify session transcript returns standalone workspace attachments + clean tree mapping
        (self.ws / "src").mkdir()
        (self.ws / "src" / "main.py").write_text("print('main')\n", encoding="utf-8")
        codex_home = self.root / ".codex"
        rollout = codex_home / "sessions" / "2026" / "12" / "06" / "rollout-sess-ws-1.jsonl"
        rollout.parent.mkdir(parents=True)
        rollout.write_text(
            "\n".join([
                json.dumps({"type": "session_meta", "payload": {"id": "sess-ws-1", "cwd": str(self.ws), "source": "cli"}}),
                json.dumps({"type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "check report.md"}]}}),
            ]) + "\n",
            encoding="utf-8",
        )
        transcript = build_full_transcript("sess-ws-1", codex_home=codex_home, lang="zh")
        self.assertEqual(transcript["workspace_context"]["mode"], "all")
        self.assertEqual(transcript["workspace_context"]["batch_count"], 1)
        self.assertIn("report.md", transcript["workspace_context"]["included_files"])
        self.assertIn("src/main.py", transcript["workspace_context"]["included_files"])
        by_rel = {f["rel_path"]: f for f in transcript["workspace_files"]}
        self.assertEqual(by_rel["report.md"]["filename"], "report.md")
        self.assertEqual(by_rel["src/main.py"]["filename"], "src__main.py")
        self.assertIn("All checks passed.", by_rel["report.md"]["content"])
        self.assertIn("工作区目录结构", transcript["content"])
        self.assertIn("src__main.py", transcript["content"])
        self.assertNotIn("print('main')", transcript["content"])
        self.assertIn("独立附件", transcript["attachment_prompt"])

    def test_collect_workspace_attachments_batches_and_prioritizes(self):
        for i in range(12):
            (self.ws / f"file_{i:02d}.py").write_text(f"X = {i}\n", encoding="utf-8")
        (self.ws / "photo.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00")
        att = collect_workspace_attachments(str(self.ws), lang="zh", batch_size=8)
        self.assertEqual(att["mode"], "all")
        self.assertEqual(len(att["files"]), 12)
        self.assertEqual(att["batch_count"], 2)
        self.assertNotIn("photo.png", att["included_files"])

        att_capped = collect_workspace_attachments(
            str(self.ws), mentioned_text="focus on file_11.py", lang="zh", max_total_files=5, batch_size=3
        )
        self.assertEqual(att_capped["mode"], "selected")
        self.assertEqual(len(att_capped["files"]), 5)
        self.assertEqual(att_capped["batch_count"], 2)
        self.assertEqual(att_capped["files"][0]["rel_path"], "file_11.py")

    def test_external_dir_task_files_captured_and_batched_in_artifacts(self):
        ext_dir = self.root / "ext_try"

        class ExternalFileRunner:
            def __init__(self, codex_bin, cwd, **kwargs):
                pass

            def run(self, prompt, *, thread_id=None, new_thread=False, event_callback=None):
                ext_dir.mkdir(exist_ok=True)
                for i in range(10):
                    (ext_dir / f"doc_{i}.txt").write_text(f"val-{i}\n", encoding="utf-8")
                return RunResult(
                    status="ok", exit_code=0, duration=0.3, thread_id="thread-ext-1",
                    summary=f"Created 10 files in {ext_dir}",
                )

            def cancel(self):
                return False

        state = BridgeState(str(self.ws), "fake-codex", codex_version="1.0", token="TOK",
                            runner_factory=ExternalFileRunner)
        server = create_server(state, port=0)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(3)))

        sub = state.subscribe()
        self.addCleanup(state.unsubscribe, sub)

        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            conn.request("POST", "/api/tasks", json.dumps({"prompt": f"Create 10 files in {ext_dir}"}),
                         {"Authorization": "Bearer TOK"})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 202)
            task_id = json.loads(resp.read())["task"]["task_id"]
        finally:
            conn.close()

        finished = None
        while True:
            ev_type, ev_data = sub.get(timeout=5)
            if ev_type == "task_finished":
                finished = ev_data
                break
        self.assertIsNotNone(finished["artifacts_meta"])
        self.assertEqual(finished["artifacts_meta"]["file_count"], 10)
        self.assertEqual(finished["artifacts_meta"]["batch_count"], 2)

        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            conn.request("GET", f"/api/tasks/{task_id}/artifacts", headers={"Authorization": "Bearer TOK"})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            art = json.loads(resp.read())
            self.assertEqual(len(art["files"]), 10)
            self.assertEqual(art["batch_count"], 2)
        finally:
            conn.close()

    def test_over_four_batches_switches_to_tree_only_and_read_block_fetches_files(self):
        # Create 35 files (> 4 batches * 8 = 32)
        for i in range(35):
            (self.ws / f"item_{i:02d}.py").write_text(f"N = {i}\n", encoding="utf-8")

        att = collect_workspace_attachments(str(self.ws), lang="zh")
        self.assertEqual(att["mode"], "tree_only")
        self.assertEqual(att["files"], [])
        self.assertEqual(att["batch_count"], 0)
        self.assertEqual(att["total_eligible_files"], 35)
        self.assertIn("[read]", att["tree_markdown"])
        self.assertIn("item_00.py", att["tree_markdown"])

        # Verify [read] fast path in BridgeState never launches Codex/DSH runner
        def fail_if_called(*args, **kwargs):
            raise AssertionError("Runner should not be invoked for [read] tasks")

        state = BridgeState(str(self.ws), "fake-codex", codex_version="1.0", token="TOK",
                            runner_factory=fail_if_called)
        server = create_server(state, port=0)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close(), thread.join(3)))

        sub = state.subscribe()
        self.addCleanup(state.unsubscribe, sub)

        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            conn.request(
                "POST", "/api/tasks",
                json.dumps({"prompt": "item_01.py\n- `item_34.py` # inspect last\nmissing.py", "read_files": True}),
                {"Authorization": "Bearer TOK"},
            )
            resp = conn.getresponse()
            self.assertEqual(resp.status, 202)
            task_id = json.loads(resp.read())["task"]["task_id"]
        finally:
            conn.close()

        finished = None
        while True:
            ev_type, ev_data = sub.get(timeout=5)
            if ev_type == "task_finished":
                finished = ev_data
                break
        self.assertEqual(finished["status"], "ok")
        self.assertEqual(finished["artifacts_meta"]["file_count"], 2)
        self.assertIn("missing.py", finished["receipt"])

        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            conn.request("GET", f"/api/tasks/{task_id}/artifacts", headers={"Authorization": "Bearer TOK"})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            art = json.loads(resp.read())
            by_name = {f["filename"]: f["content"] for f in art["files"]}
            self.assertEqual(by_name["item_01.py"].strip(), "N = 1")
            self.assertEqual(by_name["item_34.py"].strip(), "N = 34")
        finally:
            conn.close()

    def test_read_only_and_summary_system_paths_never_produce_false_artifacts(self):
        ext_existing = self.root / "preexisting_dir"
        ext_existing.mkdir()
        (ext_existing / "sys_file.ini").write_text("secret=1\n", encoding="utf-8")

        class SummaryMentionsDirRunner:
            def __init__(self, codex_bin, cwd, **kwargs):
                pass

            def run(self, prompt, *, thread_id=None, new_thread=False, event_callback=None):
                return RunResult(
                    status="ok", exit_code=0, duration=0.1, thread_id="thread-ro-1",
                    summary=f"Found python in {ext_existing} and C:\\Windows\\System32\\cmd.exe",
                )

            def cancel(self):
                return False

        state = BridgeState(str(self.ws), "fake-codex", codex_version="1.0", token="TOK",
                            runner_factory=SummaryMentionsDirRunner)
        sub = state.subscribe()
        self.addCleanup(state.unsubscribe, sub)

        # Even in non-read-only mode, a dir only mentioned in summary (not before) must NOT be diffed as newly created!
        state.start_task("Check python version", sandbox="danger-full-access")
        while True:
            ev_type, ev_data = sub.get(timeout=5)
            if ev_type == "task_finished":
                self.assertIsNone(ev_data["artifacts_meta"])
                break

        # In read-only mode, artifacts are skipped completely.
        state.start_task(f"Inspect {ext_existing}", sandbox="read-only", new_thread=True)
        while True:
            ev_type, ev_data = sub.get(timeout=5)
            if ev_type == "task_finished":
                self.assertIsNone(ev_data["artifacts_meta"])
                break


if __name__ == "__main__":
    unittest.main()
