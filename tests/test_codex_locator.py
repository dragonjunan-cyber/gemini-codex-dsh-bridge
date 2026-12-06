import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from bridge import codex_locator


class CodexLocatorTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.binary = self.root / "codex"
        self.binary.touch()
        environment = patch.dict(os.environ, {}, clear=False)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("CODEX_BIN", None)

    def test_explicit_path_wins_over_environment_and_path(self):
        os.environ["CODEX_BIN"] = str(self.root / "missing")
        with patch.object(codex_locator, "which_on_path") as which:
            self.assertEqual(codex_locator.locate_codex_binary(str(self.binary)), str(self.binary))
            which.assert_not_called()

    def test_environment_path(self):
        os.environ["CODEX_BIN"] = str(self.binary)
        self.assertEqual(codex_locator.locate_codex_binary(), str(self.binary))

    def test_path_search(self):
        with patch.object(codex_locator, "which_on_path", return_value=str(self.binary)) as which:
            self.assertEqual(codex_locator.locate_codex_binary(), str(self.binary))
            names = ("codex.exe", "codex.cmd", "codex.bat") if os.name == "nt" else ("codex",)
            which.assert_called_once_with(names)

    def test_missing_error_includes_installation_hint(self):
        with patch.object(codex_locator, "which_on_path", return_value=None), \
                patch.object(codex_locator, "_is_file", return_value=False), \
                patch.object(codex_locator, "_msix_codex", return_value=None):
            with self.assertRaisesRegex(FileNotFoundError, r"npm install.*--codex-bin"):
                codex_locator.locate_codex_binary()

    def test_path_search_skips_current_and_relative_entries(self):
        trusted = self.root / "trusted"
        trusted.mkdir()
        name = "codex.cmd" if os.name == "nt" else "codex"
        for folder in (self.root, trusted):
            candidate = folder / name
            candidate.touch()
            candidate.chmod(0o755)
        os.environ["PATH"] = os.pathsep.join((".", str(self.root), "relative", str(trusted)))
        with patch("bridge.process_args.os.getcwd", return_value=str(self.root)):
            self.assertEqual(codex_locator.locate_codex_binary(), str(trusted / name))

    def test_invalid_explicit_path_is_reported(self):
        with self.assertRaisesRegex(FileNotFoundError, "--codex-bin"):
            codex_locator.locate_codex_binary(str(self.root))

    def test_msix_fallback_sorts_versions_and_skips_gui(self):
        for version, program in (("3.0.0.0", "codex.exe"), ("10.1.0.0", "codex.exe"), ("20.0.0.0", "Codex.exe")):
            app = self.root / f"OpenAI.Codex_{version}_x64__publisher" / "app"
            executable = (app / "resources" if version != "20.0.0.0" else app) / program
            executable.parent.mkdir(parents=True)
            executable.touch()
        output = "\n".join(str(path) for path in sorted(self.root.glob("OpenAI*")))
        with patch.object(Path, "iterdir", side_effect=PermissionError), patch.object(
                subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout=output)) as run:
            self.assertEqual(codex_locator._msix_codex(), str(
                self.root / "OpenAI.Codex_10.1.0.0_x64__publisher" / "app" / "resources" / "codex.exe"))
            self.assertIn("Get-AppxPackage", run.call_args.args[0][-1])
