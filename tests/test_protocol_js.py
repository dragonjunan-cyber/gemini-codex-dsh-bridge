import json
import shutil
import struct
import subprocess
import unittest
from html.parser import HTMLParser
from pathlib import Path


from bridge import __version__ as BRIDGE_VERSION

ROOT = Path(__file__).resolve().parents[1]
EXTENSION = ROOT / "extension"
NODE = shutil.which("node")
SELECTOR_KEYS = {
    "modelResponses", "userMessages", "codeBlocks", "codeBlockLang", "codeBlockText",
    "inputBox", "fileInput", "attachmentChip", "sendButton", "stopButton", "streamingIndicator",
}


class ExtensionTests(unittest.TestCase):
    def node(self, *arguments):
        self.assertIsNotNone(NODE, "The extension tests require Node.js on PATH")
        result = subprocess.run([NODE, *arguments], cwd=ROOT, capture_output=True, timeout=20)
        output = (result.stdout + result.stderr).decode("utf-8", errors="replace")
        self.assertEqual(result.returncode, 0, output)

    def test_javascript_syntax(self):
        scripts = sorted(EXTENSION.rglob("*.js"))
        self.assertGreaterEqual(len(scripts), 4)
        for script in scripts:
            with self.subTest(script=script.name):
                self.node("--check", str(script))

    def test_manifest_and_icon_assets(self):
        manifest = json.loads((EXTENSION / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["manifest_version"], 3)
        self.assertEqual(manifest["name"], "Gemini-Codex Bridge")
        self.assertEqual(manifest["version"], BRIDGE_VERSION)
        self.assertEqual(set(manifest["permissions"]), {"sidePanel", "storage", "tabs"})
        gemini = "https://gemini.google.com/*"
        self.assertEqual(set(manifest["host_permissions"]), {gemini, "http://127.0.0.1/*", "http://localhost/*"})
        self.assertEqual(manifest["background"], {"service_worker": "background.js"})
        self.assertEqual(manifest["side_panel"], {"default_path": "sidepanel.html"})
        self.assertEqual(manifest["action"]["default_title"], "Open Gemini-Codex Bridge")
        content = manifest["content_scripts"][0]
        self.assertEqual(content["matches"], [gemini])
        self.assertEqual(content["js"], ["protocol.js", "content.js"])
        self.assertEqual(content["run_at"], "document_idle")
        self.assertIn({"resources": ["selectors.json"], "matches": [gemini]}, manifest["web_accessible_resources"])
        paths = [*content["js"], *content["css"], "sidepanel.html", "sidepanel.css", "sidepanel.js", "background.js"]
        for filename in paths:
            with self.subTest(filename=filename):
                self.assertTrue((EXTENSION / filename).is_file())
        self.assertEqual(manifest["icons"], manifest["action"]["default_icon"])
        for size in (16, 48, 128):
            path = EXTENSION / manifest["icons"][str(size)]
            self.assertEqual(path.name, f"icon{size}.png")
            png = path.read_bytes()
            self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
            self.assertEqual(struct.unpack(">II", png[16:24]), (size, size))
            self.assertIn(b"IDAT", png)

    def test_selectors_schema(self):
        selectors = json.loads((EXTENSION / "selectors.json").read_text(encoding="utf-8"))
        self.assertEqual(set(selectors), SELECTOR_KEYS)
        for key, values in selectors.items():
            with self.subTest(category=key):
                self.assertIsInstance(values, list)
                self.assertGreaterEqual(len(values), 1 if key == "fileInput" else 2)
                self.assertTrue(all(isinstance(value, str) and value.strip() for value in values))
                self.assertEqual(len(values), len(set(values)))

    def test_codex_block_parsing(self):
        self.node("-e", r"""
const assert = require("node:assert/strict");
const { parseCodexBlock } = require("./extension/protocol.js");
assert.deepEqual(parseCodexBlock("Do it.", " Codex "), { prompt: "Do it.", options: {} });
assert.deepEqual(parseCodexBlock("Fix the parser.", "Codex-Task"), { prompt: "Fix the parser.", options: {} });
assert.deepEqual(
  parseCodexBlock("@CODEX\r\n@new-thread\r\n@read-only\r\n@model test/model\r\n@effort high\r\nInspect the repo.\r\n@file.js", "text"),
  { prompt: "Inspect the repo.\n@file.js",
    options: { new_thread: true, sandbox: "read-only", model: "test/model", effort: "high" } }
);
for (const sandbox of ["read-only", "workspace-write", "danger-full-access"]) {
  assert.equal(parseCodexBlock("@" + sandbox + "\nCheck tests.", "codex").options.sandbox, sandbox);
}
assert.deepEqual(parseCodexBlock("Goal\n@new-thread", "codex"), { prompt: "Goal\n@new-thread", options: {} });
assert.equal(parseCodexBlock("print(1)", "python"), null);
assert.equal(parseCodexBlock("echo hi", "bash"), null);
assert.equal(parseCodexBlock("@codex-other\nignore", "text"), null);
assert.equal(parseCodexBlock("body first\n@codex", "text"), null);
assert.equal(parseCodexBlock(" @codex \n @new-thread ", "codex"), null);
assert.equal(parseCodexBlock(" \n ", "codex-task"), null);
""")

    def test_markdown_extraction_and_nested_fences(self):
        self.node("-e", r"""
const assert = require("node:assert/strict");
const { extractTasksFromMarkdown } = require("./extension/protocol.js");
const doc = [
  "# Notes", "```python", "print(1)", "```", "```bash", "echo hi", "```",
  "````codex", "Use this example:", "```js", "let n = 1;", "```", "Then test.", "````",
  "```codex-task", "@new-thread", "Second", "```",
  "```text", "@codex", "Third", "```",
  "```codex", "@read-only", "```",
  "````text", "```codex", "This is quoted, not a task", "```", "````",
  "```codex", "An unclosed block is not complete",
].join("\n");
assert.deepEqual(extractTasksFromMarkdown(doc), [
  { prompt: "Use this example:\n```js\nlet n = 1;\n```\nThen test.", options: {} },
  { prompt: "Second", options: { new_thread: true } },
  { prompt: "Third", options: {} },
]);
assert.deepEqual(extractTasksFromMarkdown("   ```CoDeX\r\n中文\r\n   `````"), [{prompt: "中文", options: {}}]);
""")

    def test_done_hash_browser_export_and_bootstrap_consistency(self):
        self.node("-e", r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const p = require("./extension/protocol.js");
assert.equal(p.detectDoneSignal("All verified.\n[gcb:done]"), true);
assert.equal(p.detectDoneSignal("All verified.\r\n  [GCB:DONE]  \r\n \r\n"), true);
assert.equal(p.detectDoneSignal("Use [GCB:DONE] when finished."), false);
assert.equal(p.detectDoneSignal("Mention [GCB:DONE]"), false);
assert.equal(p.detectDoneSignal("[GCB:DONE]\nMore to do."), false);
assert.equal(p.detectDoneSignal("> [GCB:DONE]"), false);
assert.equal(p.detectDoneSignal(""), false);
assert.equal(p.detectDoneSignal("GCB:DONE"), false);
assert.equal(p.detectDoneSignal("[GCB:DONE SOON]"), false);
const hash = p.hashTask("检查 🐍", { new_thread: true, effort: "high" });
assert.match(hash, /^[a-f0-9]{16}$/);
assert.equal(hash, p.hashTask("检查 🐍", { effort: "high", new_thread: true }));
assert.notEqual(hash, p.hashTask("检查", { effort: "high", new_thread: true }));
assert.notEqual(hash, p.hashTask("检查 🐍", { effort: "low", new_thread: true }));
assert.equal(p.hashTask("x"), p.hashTask("x", {}));
const sandbox = { TextEncoder };
vm.runInNewContext(fs.readFileSync("extension/protocol.js", "utf8"), sandbox);
assert.equal(sandbox.GCBProtocol.hashTask("检查 🐍", { new_thread: true, effort: "high" }), hash);
for (const lang of ["en", "zh"]) {
  const text = fs.readFileSync("prompts/gemini_bootstrap_" + lang + ".md", "utf8").replace(/\r\n/g, "\n");
  assert.equal(p.BOOTSTRAP_PROMPTS[lang], text);
  assert.equal(sandbox.GCBProtocol.BOOTSTRAP_PROMPTS[lang], text);
  assert.equal(p.extractTasksFromMarkdown(text).length, 1);

  const dshText = fs.readFileSync("prompts/gemini_dsh_bootstrap_" + lang + ".md", "utf8").replace(/\r\n/g, "\n");
  assert.equal(p.DSH_BOOTSTRAP_PROMPTS[lang], dshText);
  assert.equal(sandbox.GCBProtocol.DSH_BOOTSTRAP_PROMPTS[lang], dshText);
  assert.equal(p.extractTasksFromMarkdown(dshText).length, 1);
}
""")

    def test_sse_stream_separates_frames_and_utf8_chunks(self):
        self.node("-e", r"""
const assert = require("node:assert/strict");
const { readSSE } = require("./extension/protocol.js");
const wire = Buffer.from(": ping\r\n\r\nevent: snapshot\r\ndata: {\"text\":\"中文\"}\r\n\r\n" +
  "event: task_finished\ndata: {\"receipt\":\ndata: \"done\"}\n\n" +
  "event: task_log\ndata: incomplete");
const body = new ReadableStream({
  start(controller) {
    for (const byte of wire) controller.enqueue(Uint8Array.of(byte));
    controller.close();
  }
});
const seen = [];
readSSE(body, (event, payload) => seen.push([event, JSON.parse(payload)])).then(() => {
  assert.deepEqual(seen, [["snapshot", { text: "中文" }], ["task_finished", { receipt: "done" }]]);
}).catch(error => { console.error(error); process.exitCode = 1; });
""")

    def test_split_transcript_chunks_preserves_text_and_includes_protocol_once(self):
        self.node("-e", r"""
const assert = require("node:assert/strict");
const { splitTranscriptChunks } = require("./extension/protocol.js");
const protocol = "@codex\n[GCB:DONE]";
const suffix = "\n\n" + protocol;
const firstParagraph = "paragraph ".repeat(11) + "\n\n";
const content = firstParagraph + "line\n".repeat(30) + "🐍".repeat(1000);
const maxChars = 240;
const chunks = splitTranscriptChunks(content, { maxChars, lang: "en", protocol });
assert.ok(chunks.length > 9);
function body(chunk) { return chunk.slice(chunk.indexOf("\n\n") + 2); }
assert.equal(body(chunks[0]), firstParagraph);
for (const [index, chunk] of chunks.entries()) {
  assert.ok(chunk.length <= maxChars);
  assert.ok(chunk.startsWith("Part " + (index + 1) + "/" + chunks.length + "\n"));
  if (index < chunks.length - 1) {
    assert.match(chunk, /Reply only "Received part/);
    assert.doesNotMatch(chunk, /\[GCB:DONE\]/);
    assert.doesNotMatch(body(chunk), /[\uD800-\uDBFF]$/);
  }
}
assert.ok(chunks.at(-1).endsWith(suffix));
assert.equal(chunks.map(body).join("").slice(0, -suffix.length), content);
assert.match(splitTranscriptChunks("你好", { protocol })[0], /^Part 1\/1.*\n.*最后一段/);
assert.match(splitTranscriptChunks("Default protocol", { lang: "en" })[0], /\[GCB:DONE\]/);
assert.deepEqual(splitTranscriptChunks(""), []);
assert.throws(() => splitTranscriptChunks("abc", { maxChars: 0 }), RangeError);
""")

    def test_extension_workflow_guards(self):
        self.node("tests/check_extension_workflow.js")

    def test_session_picker_controls_in_sidepanel(self):
        class Panel(HTMLParser):
            elements = {}

            def handle_starttag(self, tag, attrs):
                element = dict(attrs)
                if identifier := element.get("id"):
                    self.elements[identifier] = (tag, element)

        panel = Panel()
        panel.feed((EXTENSION / "sidepanel.html").read_text(encoding="utf-8"))
        controls = {"workspace-unbound": "p", "session-title": "dd", "sessions-picker": "details",
                    "sessions-query": "input", "sessions-refresh": "button", "sessions-list": "div",
                    "handoff-lang": "select", "handoff-mode": "select", "switch-session": "button",
                    "inject-handoff": "button", "handoff-fallback": "div", "download-transcript": "button",
                    "send-transcript-chunks": "button", "new-workspace-form": "form", "new-workspace-path": "input",
                    "recent-workspaces": "datalist", "new-session-inject": "button", "new-session-bind": "button",
                    "pick-workspace": "button"}
        self.assertEqual({key: panel.elements[key][0] for key in controls}, controls)
        self.assertEqual(panel.elements["switch-session"][1]["aria-controls"], "sessions-picker")
        self.assertEqual(panel.elements["new-workspace-path"][1]["list"], "recent-workspaces")
