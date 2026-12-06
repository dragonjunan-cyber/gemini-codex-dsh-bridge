from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from bridge.git_utils import capture_git_snapshot, collect_git_changes, get_full_diff, get_git_branch, is_git_repo
from bridge.receipt import format_receipt


class GitReceiptTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True)

    @unittest.skipUnless(shutil.which("git"), "Git is needed for repository integration tests")
    def test_staged_and_unstaged_diffs_and_untracked_files(self):
        self.git("init", "-b", "bridge-test")
        tracked = self.root / "tracked.txt"
        tracked.write_text("baseline\n", encoding="utf-8")
        self.git("add", "tracked.txt")
        self.git("-c", "user.name=Bridge Tests", "-c", "user.email=test@example.invalid", "commit", "-m", "baseline")
        before = capture_git_snapshot(str(self.root))
        self.assertEqual(get_git_branch(str(self.root)), "bridge-test")
        self.assertTrue(is_git_repo(str(self.root)))
        tracked.write_text("baseline\nstaged addition\n", encoding="utf-8")
        self.git("add", "tracked.txt")
        tracked.write_text("baseline\nstaged addition\nworking addition\n", encoding="utf-8")
        (self.root / "未跟踪 notes.txt").write_text("untracked", encoding="utf-8")

        changes = collect_git_changes(str(self.root))
        self.assertEqual(changes["branch"], "bridge-test")
        self.assertIn("MM tracked.txt", changes["status_short"])
        self.assertIn("tracked.txt", changes["diff_stat"])
        self.assertIn("+staged addition", changes["diff_preview"])
        self.assertIn("+working addition", changes["diff_preview"])
        self.assertEqual(changes["untracked_files"], ["未跟踪 notes.txt"])
        self.assertFalse(changes["diff_truncated"])
        after = capture_git_snapshot(str(self.root))
        self.assertEqual(before["head"], after["head"])
        self.assertNotEqual(before["diff_preview"], after["diff_preview"])
        short = collect_git_changes(str(self.root), max_diff_chars=75)
        self.assertTrue(short["diff_truncated"])
        self.assertLessEqual(len(short["diff_preview"]), 75)
        self.assertTrue(short["diff_preview"].endswith("[diff truncated]"))
        self.assertEqual(get_full_diff(str(self.root))["diff"], changes["diff_preview"])
        self.assertIn("+working addition", format_receipt("ok", 1, 0, summary="Updated", git_changes=changes))

    @unittest.skipUnless(shutil.which("git"), "Git is needed for repository integration tests")
    def test_subtree_scopes_status_stat_diffs_and_renames(self):
        self.git("init")
        inside = self.root / "app"
        outside = self.root / "sibling"
        inside.mkdir()
        outside.mkdir()
        (inside / "work.txt").write_text("baseline\n", encoding="utf-8")
        (outside / "private.txt").write_text("baseline\n", encoding="utf-8")
        (outside / "moved.txt").write_text("source baseline\n", encoding="utf-8")
        self.git("add", ".")
        self.git("-c", "user.name=Bridge Tests", "-c", "user.email=test@example.invalid", "commit", "-m", "baseline")
        (inside / "work.txt").write_text("public change\n", encoding="utf-8")
        (outside / "private.txt").write_text("outside-secret-text\n", encoding="utf-8")
        (outside / "untracked-secret.txt").touch()
        (inside / "visible.txt").touch()
        self.git("add", "sibling/private.txt")
        self.git("mv", "sibling/moved.txt", "app/inside-move.txt")

        changes = collect_git_changes(str(inside))
        self.assertIn("work.txt", changes["status_short"])
        self.assertIn("inside-move.txt", changes["diff_stat"])
        self.assertIn("+public change", changes["diff_preview"])
        self.assertEqual([Path(file).name for file in changes["untracked_files"]], ["visible.txt"])
        for result in (changes, get_full_diff(str(inside)), capture_git_snapshot(str(inside))):
            with self.subTest(result=result.keys()):
                content = str(result)
                self.assertNotIn("sibling", content)
                self.assertNotIn("private.txt", content)
                self.assertNotIn("outside-secret", content)
                self.assertNotIn("untracked-secret", content)

    @unittest.skipUnless(shutil.which("git"), "Git is needed for repository integration tests")
    def test_large_text_and_binary_diff_preview_is_bounded(self):
        self.git("init")
        large = self.root / "long.txt"
        binary = self.root / "blob.bin"
        large.write_text("baseline\n", encoding="utf-8")
        binary.write_bytes(b"\0baseline")
        self.git("add", ".")
        self.git("-c", "user.name=Bridge Tests", "-c", "user.email=test@example.invalid", "commit", "-m", "baseline")
        large.write_text("x" * 2_000_000, encoding="utf-8")
        binary.write_bytes(b"\0sample" * 300_000)
        snapshot = capture_git_snapshot(str(self.root))
        self.assertTrue(snapshot["diff_truncated"])
        self.assertLessEqual(len(snapshot["diff_preview"]), 2500)
        self.assertNotIn("GIT binary patch", snapshot["diff_preview"])
        diff = get_full_diff(str(self.root), max_chars=300)
        self.assertTrue(diff["diff_truncated"])
        self.assertLessEqual(len(diff["diff"]), 300)
        self.assertTrue(diff["diff"].endswith("[diff truncated]"))

    @unittest.skipUnless(shutil.which("git"), "Git is needed for repository integration tests")
    def test_git_ignores_repository_fsmonitor(self):
        self.git("init")
        hook = self.root / ".git" / "gcb-monitor.sh"
        hook.write_bytes(b"#!/bin/sh\nprintf called > .git/gcb-monitor-called\n")
        hook.chmod(0o755)
        self.git("config", "core.fsmonitor", str(hook))
        (self.root / "untracked.txt").touch()
        changes = collect_git_changes(str(self.root))
        self.assertIn("?? untracked.txt", changes["status_short"])
        self.assertFalse((self.root / ".git" / "gcb-monitor-called").exists())

    def test_non_git_directory(self):
        changes = collect_git_changes(str(self.root))
        self.assertEqual(changes, {"is_git_repo": False, "branch": None, "status_short": "", "diff_stat": "",
                                   "diff_preview": "", "diff_truncated": False, "untracked_files": []})
        self.assertEqual(get_full_diff(str(self.root))["diff"], "")
        self.assertFalse(capture_git_snapshot(str(self.root))["is_git_repo"])


class ReceiptTests(unittest.TestCase):
    def test_drops_diff_then_commands_before_truncating_summary(self):
        commands = [{"command": f"command-{index}-{'x' * 90}", "exit_code": 0} for index in range(12)]
        changes = {"status_short": " M sample.txt", "diff_stat": "sample.txt | 2 +-",
                   "diff_preview": "long diff line\n" * 500}
        receipt = format_receipt("ok", 2.42, 0, "12345678-abc", "Summary stays intact.", commands, changes,
                                 max_chars=800)
        self.assertLessEqual(len(receipt), 800)
        self.assertTrue(receipt.startswith("[Codex Receipt | status: ok | duration: 2.4s | exit_code: 0 | thread: 12345678]"))
        self.assertIn("Summary stays intact.", receipt)
        self.assertIn("[diff preview truncated]", receipt)
        self.assertIn("[commands truncated]", receipt)
        self.assertIn("[exit_code: 0] command-0", receipt)
        self.assertNotIn("[summary truncated]", receipt)

    def test_strict_limit_preserves_summary_marker_and_diagnostics_tail(self):
        receipt = format_receipt("failed", 600.0, 1, summary="summary line\n" * 5000,
                                 commands=[{"command": "run tests", "exit_code": 1}],
                                 stderr="discarded\n" * 5000 + "Final error", max_chars=800)
        self.assertLessEqual(len(receipt), 800)
        self.assertIn("[summary truncated]", receipt)
        self.assertIn("### Diagnostics (stderr)", receipt)
        self.assertIn("Final error", receipt)
        self.assertNotIn("run tests", receipt)

    def test_only_first_ten_commands_and_conditional_diagnostics(self):
        commands = [{"command": f"run-{index:02}", "exit_code": index} for index in range(12)]
        receipt = format_receipt("ok", 0.5, 0, summary="Done", commands=commands, stderr="noise")
        self.assertIn("[exit_code: 9] run-09", receipt)
        self.assertNotIn("run-10", receipt)
        self.assertNotIn("Diagnostics", receipt)
        self.assertIn("small error", format_receipt("failed", 2, 1, summary="Finished", stderr="small error"))
        self.assertIn("diagnostics only", format_receipt("ok", 1, 0, stderr="diagnostics only"))
        self.assertIn("[Bridge Reminder]", receipt)
        self.assertIn("@codex", receipt)
        self.assertIn("[GCB:DONE]", receipt)
