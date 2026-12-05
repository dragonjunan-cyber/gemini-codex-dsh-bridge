"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const protocol = require("../extension/protocol.js");
const selectors = require("../extension/selectors.json");
const tick = () => new Promise(resolve => setImmediate(resolve));
const runScript = (file, context) => vm.runInNewContext(fs.readFileSync("extension/" + file, "utf8"), {
  GCBProtocol: protocol, crypto: require("node:crypto").webcrypto, console, ...context,
});

class Control {
  constructor() {
    this.handlers = {};
    this.dataset = {};
    this.value = "";
    this.textContent = "";
    this.hidden = true;
    this.children = [];
  }
  addEventListener(type, handler) { this.handlers[type] = handler; }
  emit(type) { this.handlers[type]?.({ preventDefault() {}, target: this }); }
  focus() { this.focused = true; }
  click() { this.emit("click"); }
  querySelectorAll() { return []; }
  replaceChildren(...nodes) { this.children = nodes; }
  append(...nodes) { this.children.push(...nodes); }
  setAttribute() {}
  remove() {}
  toggleAttribute(name, present) { this[name] = present; }
}

async function panelFixture(cwd = "C:/active", options = {}) {
  const controls = new Map();
  const node = id => {
    if (!controls.has(id)) controls.set(id, new Control());
    return controls.get(id);
  };
  node("prompt").closest = () => node("composer-card");
  const modes = ["manual", "semi", "full"].map(mode => Object.assign(node(mode), { value: mode }));
  const backends = ["codex", "dsh"].map(b => Object.assign(node("backend-" + b), { value: b }));
  const requests = [];
  const commands = [];
  const clipboard = [];
  const downloads = [];
  const storage = { bridgeConnection: { url: "http://127.0.0.1:8765", token: "token", reconnect: true } };
  let stream, receive, finishPost;
  let currentTask = null;
  let workspace = {
    cwd, cwd_locked: Boolean(options.locked), binding_id: "first-binding", active_session: null,
    backend: "codex",
    backends: { codex: { available: true, version: "0.1" }, dsh: { available: true, version: "0.2.2" } },
  };
  let workspaceSelections = 0;
  let history = [];
  const sessions = [
    { id: "new-session", title: "Experiment A", cwd: "C:/research/experiment", cwd_exists: true, git_branch: "main" },
    { id: "gone-session", title: "Missing workspace", cwd: "C:/deleted", cwd_exists: false },
  ];
  let clock = 10;
  let pageKey = "chat";
  let badTarget = false;
  let generationPoll = 0;
  let responseCount = 0;
  let unblockReply;
  const transcript = {
    filename: "codex-session-new-session.md", mime_type: "text/markdown",
    content: options.long ? "History paragraph with emoji 🐍.\n\n".repeat(620) : "# Full transcript\n\nHello Codex.",
    inline_prompt: options.long ? null : "Complete inline history and protocol",
    attachment_prompt: "Read the Markdown attachment first.",
    collaboration_protocol: "@codex\n[GCB:DONE]", rollout_available: true,
  };
  const tabId = 7;
  const windowId = 3;
  const send = (type, data) => stream.enqueue(new TextEncoder().encode(
    "event: " + type + "\ndata: " + JSON.stringify(data) + "\n\n",
  ));
  const chrome = {
    windows: { getCurrent: async () => ({ id: windowId }) },
    storage: { local: { get: async () => storage, set: async patch => Object.assign(storage, patch) } },
    runtime: {
      connect: () => ({
        postMessage() {}, onMessage: { addListener() {} }, onDisconnect: { addListener() {} },
      }),
      onMessage: { addListener: listener => { receive = listener; } },
      sendMessage: async message => {
        commands.push(message);
        if (message.command === "GET_PAGE_STATUS") {
          const status = { ok: true, pageKey: badTarget ? "wrong" : pageKey, tabId, hasInput: true };
          if (generationPoll === 1) {
            generationPoll += 1;
            if (options.holdReply) await new Promise(resolve => { unblockReply = resolve; });
            return { ...status, generating: true, responseCount };
          }
          if (generationPoll === 2) {
            generationPoll = 0;
            responseCount += 1;
          }
          return { ...status, generating: false, responseCount };
        }
        if (message.command === "ATTACH_FILE") {
          return { ok: true, attached: !options.attachmentFails, filled: !options.fillFails, pageKey };
        }
        if (message.command === "FILL_PROMPT") {
          if (options.fillFails) return { ok: false, reason: "Editor unavailable" };
          if (!message.payload.autoSend) return { ok: true, filled: true, sent: false };
          if (options.chunkSends) {
            generationPoll = 1;
            if (options.newChat && !responseCount) pageKey = "new-chat";
            return { ok: true, filled: true, sent: true, pageKey };
          }
          return { ok: false, sent: false, filled: false, reason: "draft_not_empty" };
        }
        return { ok: true };
      },
    },
  };
  class PanelURL extends URL {
    static createObjectURL(blob) { downloads.push({ blob }); return "blob:test"; }
    static revokeObjectURL() {}
  }
  runScript("sidepanel.js", {
    chrome, URL: PanelURL, URLSearchParams, AbortController, AbortSignal, Blob,
    navigator: { clipboard: { writeText: async value => { clipboard.push(value); } } },
    performance: { timeOrigin: 0, now: () => clock },
    setTimeout(callback, delay) {
      if (delay === 350) {
        if (options.timeoutReply) clock += 180000;
        setImmediate(callback);
      }
      return 1;
    },
    clearTimeout() {}, setInterval() {},
    document: {
      getElementById: node,
      querySelectorAll: query => query.includes("name='backend'") ? backends : query.startsWith("input") ? modes : [],
      querySelector: query => query.includes("name='backend'") ?
        backends.find(b => query.includes("value='" + b.value + "'")) :
        modes.find(mode => query.includes("value='" + mode.value + "'")),
      body: node("body"),
      createElement(tag) {
        const element = new Control();
        if (tag === "a") element.click = () => { downloads.at(-1).filename = element.download; };
        return element;
      },
    },
    fetch: async (url, request) => {
      const path = new URL(url).pathname;
      const body = request.body && JSON.parse(request.body);
      requests.push({ path, url, request, body });
      const json = value => Response.json(value);
      if (path === "/api/events") {
        return new Response(new ReadableStream({ start(controller) { stream = controller; } }),
          { headers: { "Content-Type": "text/event-stream" } });
      }
      if (path === "/api/tasks" && request.method === "POST") {
        return new Promise(resolve => {
          finishPost = task => resolve(json({ task, task_id: task.task_id }));
        });
      }
      if (path === "/api/tasks") return json({ current_task: currentTask, history });
      if (path === "/api/tasks/cancel") return json({ cancelled: true, task_id: body.task_id });
      if (path === "/api/info") return json({ ...workspace, busy: Boolean(currentTask), current_task: currentTask });
      if (path === "/api/sessions") return json({ sessions, cwd_locked: false });
      if (path === "/api/workspaces") return json({ workspaces: [{ cwd: "C:/recent", git_branch: "work" }], cwd: workspace.cwd, default_cwd: "C:/recent", cwd_locked: Boolean(workspace.cwd_locked) });
      if (path === "/api/workspace/pick") return json({ cancelled: false, cwd: "E:/picked-folder" });
      if (path === "/api/backend/select") {
        workspace = { ...workspace, backend: body.backend, binding_id: "backend-" + body.backend,
          thread_id: null, active_session: null, busy: false };
        send("session_attached", { info: workspace, session: null, active_session: null });
        return json({ info: workspace });
      }
      if (path === "/api/workspace/select") {
        workspaceSelections += 1;
        workspace = { ...workspace, cwd: body.cwd || "C:/recent", binding_id: "workspace-" + workspaceSelections,
          thread_id: null, active_session: null, busy: false };
        send("session_attached", { info: workspace, session: null, active_session: null });
        return json({ info: workspace });
      }
      if (path === "/api/sessions/select") {
        const session = sessions.find(item => item.id === body.session_id);
        workspace = { cwd: session.cwd, binding_id: "session-binding", thread_id: session.id, active_session: session, busy: false };
        send("session_attached", { info: workspace, session, active_session: session });
        return json({ info: workspace, session });
      }
      if (path === "/api/sessions/new-session/handoff") return json({ handoff_prompt: "Handoff for Experiment A" });
      if (path === "/api/sessions/new-session/transcript") return json(transcript);
      throw Error("Unexpected request: " + path);
    },
  });
  const pause = async () => { await tick(); await tick(); };
  await pause();
  const snapshot = () => send("snapshot", { ...workspace, busy: currentTask !== null, current_task: currentTask });
  snapshot();
  await pause();
  return {
    node, requests, commands, pause, modes, backends, snapshot, clipboard, downloads, transcript,
    releaseReply: () => unblockReply?.(),
    posts: () => requests.filter(item => item.path === "/api/tasks" && item.request.method === "POST"),
    setTime: value => { clock = value; },
    replacePage: () => { pageKey = "other-chat"; badTarget = true; },
    publish: (event, blockId, detectedAt) => receive({
      type: "GCB_PAGE_EVENT", event, windowId, tabId,
      data: { pageKey: "chat", blockId, prompt: "Prompt for " + blockId, options: {}, detectedAt },
    }),
    startTask: (body, taskId) => {
      currentTask = { ...body, task_id: taskId, status: "running" };
      send("task_started", { task: currentTask, task_id: taskId });
      finishPost(currentTask);
    },
    complete: () => {
      const task = { ...currentTask, finished_at: "2026-12-04", status: "ok", receipt: "Receipt" };
      history = [task];
      currentTask = null;
      send("task_finished", { task, task_id: task.task_id, status: task.status, receipt: task.receipt });
    },
    restart: () => {
      currentTask = null;
      history = [];
      snapshot();
    },
  };
}

async function checkPanel() {
  const panel = await panelFixture();
  const [manual, , full] = panel.modes;
  assert.equal(panel.requests[0].url, "http://127.0.0.1:8765/api/events");
  assert.equal(panel.requests[0].request.headers.Authorization, "Bearer token");

  panel.publish("NEW_CODEX_TASK", "old", 5);
  full.emit("change");
  await panel.pause();
  panel.publish("NEW_CODEX_TASK", "delayed", 9);
  await panel.pause();
  assert.equal(panel.posts().length, 0, "Tasks detected before arming must stay manual");
  assert.equal(panel.node("prompt").value, "Prompt for old");

  panel.publish("CODEX_BLOCK_CLICK", "preview", 20);
  await panel.pause();
  assert.equal(panel.posts().length, 0, "A DOM button click may only preview");
  assert.equal(panel.node("prompt").value, "Prompt for preview");
  assert.equal(panel.node("composer-card")["data-review"], true);
  panel.node("run").click();
  await panel.pause();
  assert.equal(panel.posts().length, 1);
  panel.node("prompt").value = "Edited after clicking Run";
  panel.node("stop").click();
  await panel.pause();
  assert.equal(panel.requests.filter(item => item.path.endsWith("/cancel")).length, 0);
  panel.startTask(panel.posts()[0].body, "task-1");
  await panel.pause();
  assert.equal(panel.node("prompt").value, "Prompt for old", "Accepting consumes the original block even after edits");
  const cancelled = panel.requests.filter(item => item.path.endsWith("/cancel"));
  assert.deepEqual(cancelled.map(item => item.body), [{ task_id: "task-1" }]);
  panel.restart();
  await panel.pause();
  assert.match(panel.node("notice").textContent, /interrupted task/);
  assert.equal(panel.node("run").disabled, false, "An idle restarted Bridge must release the old run");

  panel.node("bridge-url").value = "http://localhost:9876";
  panel.node("connection-form").emit("submit");
  await panel.pause();
  panel.snapshot();
  await panel.pause();
  assert.equal(panel.node("prompt").value, "", "Switching Bridge clears the old composer and queue");
  panel.node("skip").click();
  await panel.pause();
  assert.equal(panel.node("prompt").value, "");

  manual.emit("change");
  panel.setTime(30);
  full.emit("change");
  await panel.pause();
  panel.replacePage();
  panel.publish("NEW_CODEX_TASK", "wrong-chat", 31);
  await panel.pause();
  assert.equal(panel.posts().length, 1);
  assert.match(panel.node("notice").textContent, /conversation is unavailable or changed/);

  const draft = await panelFixture();
  draft.modes[2].emit("change");
  await draft.pause();
  draft.publish("NEW_CODEX_TASK", "fresh", 11);
  await draft.pause();
  assert.ok(draft.commands.some(message => message.command === "GET_PAGE_STATUS" &&
    message.tabId === 7 && message.payload.expectedPageKey === "chat"));
  assert.equal(draft.posts().length, 1);
  draft.startTask(draft.posts()[0].body, "task-2");
  await draft.pause();
  draft.complete();
  await draft.pause();
  assert.equal(draft.commands.find(message => message.command === "FILL_PROMPT").payload.requireEmpty, true);
  assert.match(draft.node("notice").textContent, /unsent draft/);
  draft.publish("NEW_CODEX_TASK", "after-pause", 12);
  await draft.pause();
  assert.equal(draft.posts().length, 1);

  const semi = await panelFixture();
  semi.node("pairing-token").value = "new-token-after-restart";
  semi.node("connection-form").emit("submit");
  await semi.pause();
  semi.snapshot();
  await semi.pause();
  assert.equal(semi.modes[0].checked, undefined, "Reconnecting with a new token must not downgrade Semi-Auto to Manual");
  semi.node("prompt").value = "Write desktop test file";
  semi.node("run").click();
  await semi.pause();
  assert.equal(semi.posts().length, 1);
  semi.startTask(semi.posts()[0].body, "task-semi-1");
  await semi.pause();
  semi.complete();
  await semi.pause();
  const autoFill = semi.commands.find(message => message.command === "FILL_PROMPT");
  assert.ok(autoFill && autoFill.payload.autoSend === true, "Semi-Auto must auto-send receipt after reconnect");
  assert.notEqual(semi.modes[0].checked, true, "A single receipt fill error must not silently switch Semi-Auto to Manual");
}

async function checkSessionPicker() {
  const unbound = await panelFixture(null);
  assert.equal(unbound.node("workspace-unbound").hidden, false);
  assert.equal(unbound.node("sessions-picker").open, true);
  assert.equal(unbound.node("sessions-query").focused, undefined, "Connecting keeps the workspace form in view");
  assert.equal(unbound.node("run").disabled, true);
  const [firstRow, missingRow] = unbound.node("sessions-list").children;
  assert.equal(missingRow.children.at(-1).children[0].disabled, true);
  unbound.node("handoff-lang").value = "en";
  unbound.node("handoff-mode").value = "summary";
  firstRow.children.at(-1).children[0].click();
  await unbound.pause();
  const select = unbound.requests.findIndex(item => item.path === "/api/sessions/select");
  const handoff = unbound.requests.findIndex(item => item.path.endsWith("/handoff"));
  assert.ok(select >= 0 && select < handoff);
  assert.deepEqual(unbound.requests[select].body, { session_id: "new-session" });
  assert.match(unbound.requests[handoff].url, /lang=en/);
  const fill = unbound.commands.find(item => item.command === "FILL_PROMPT");
  assert.equal(fill.payload.text, "Handoff for Experiment A");
  assert.equal(fill.payload.autoSend, false);
  assert.equal(fill.payload.expectedPageKey, "chat");
  assert.equal(unbound.node("session-title").textContent, "Experiment A");
  assert.equal(unbound.node("workspace-unbound").hidden, true);

  const bound = await panelFixture();
  bound.publish("NEW_CODEX_TASK", "old-workspace", 7);
  bound.publish("NEW_CODEX_TASK", "queued-workspace", 8);
  bound.modes[2].emit("change");
  await bound.pause();
  bound.node("switch-session").click();
  await bound.pause();
  bound.node("sessions-list").children[0].children.at(-1).children[1].click();
  await bound.pause();
  assert.equal(bound.node("prompt").value, "");
  assert.equal(bound.node("queue-count").hidden, true);
  assert.equal(bound.modes[1].checked, true);
  assert.equal(bound.modes[2].checked, false);
  assert.equal(bound.commands.some(item => item.command === "FILL_PROMPT"), false);
  bound.publish("NEW_CODEX_TASK", "fresh-after-switch", 20);
  await bound.pause();
  assert.equal(bound.posts().length, 0, "A workspace switch must disarm the automatic loop");
}

async function bindHistory(panel) {
  await panel.pause();
  panel.node("sessions-list").children[0].children.at(-1).children[1].click();
  await panel.pause();
}

async function checkTranscriptHandoff() {
  const inline = await panelFixture(null);
  await bindHistory(inline);
  assert.equal(inline.node("handoff-fallback").hidden, false, "Downloads are always available for bound history");
  inline.node("inject-handoff").click();
  await inline.pause();
  assert.equal(inline.commands.find(item => item.command === "FILL_PROMPT").payload.text, inline.transcript.inline_prompt);
  assert.equal(inline.commands.some(item => item.command === "ATTACH_FILE"), false);
  assert.equal(inline.requests.filter(item => item.path.endsWith("/transcript")).length, 1);
  inline.node("handoff-mode").value = "file";
  inline.node("inject-handoff").click();
  await inline.pause();
  assert.equal(inline.commands.filter(item => item.command === "ATTACH_FILE").length, 1);

  const attached = await panelFixture(null, { long: true });
  await bindHistory(attached);
  attached.node("inject-handoff").click();
  await attached.pause();
  const upload = attached.commands.find(item => item.command === "ATTACH_FILE");
  assert.equal(upload.payload.expectedPageKey, "chat");
  assert.equal(upload.payload.filename, attached.transcript.filename);
  assert.equal(upload.payload.content, attached.transcript.content);
  assert.equal(upload.payload.promptText, attached.transcript.attachment_prompt);
  assert.equal(attached.node("send-transcript-chunks").hidden, true);

  const fallback = await panelFixture(null, { long: true, attachmentFails: true, chunkSends: true, newChat: true });
  await bindHistory(fallback);
  fallback.node("inject-handoff").click();
  await fallback.pause();
  assert.equal(fallback.node("send-transcript-chunks").hidden, false);
  assert.match(fallback.node("send-transcript-chunks").textContent, /共 3 段/);
  fallback.node("download-transcript").click();
  await fallback.pause();
  assert.equal(fallback.downloads[0].filename, fallback.transcript.filename);
  assert.equal(await fallback.downloads[0].blob.text(), fallback.transcript.content);
  assert.equal(fallback.commands.find(item => item.command === "FILL_PROMPT").payload.text, fallback.transcript.attachment_prompt);
  const from = fallback.commands.length;
  fallback.node("send-transcript-chunks").click();
  for (let i = 0; i < 6; i += 1) await fallback.pause();
  const sequence = fallback.commands.slice(from);
  const fills = sequence.filter(item => item.command === "FILL_PROMPT");
  assert.equal(fills.length, 3);
  assert.deepEqual(fills.map(item => item.payload.autoSend), [true, true, false]);
  assert.deepEqual(fills.map(item => item.payload.expectedPageKey), ["chat", "new-chat", "new-chat"]);
  assert.match(fills[0].payload.text, /^Part 1\/3\n/);
  assert.match(fills[2].payload.text, /\[GCB:DONE\]$/);
  assert.ok(sequence.slice(sequence.indexOf(fills[0]) + 1, sequence.indexOf(fills[1]))
    .filter(item => item.command === "GET_PAGE_STATUS").length >= 2);

  const stopped = await panelFixture(null, { long: true, attachmentFails: true, chunkSends: true, holdReply: true });
  await bindHistory(stopped);
  stopped.node("inject-handoff").click();
  await stopped.pause();
  stopped.node("send-transcript-chunks").click();
  await stopped.pause();
  stopped.node("stop").click();
  await stopped.pause();
  stopped.releaseReply();
  await stopped.pause();
  assert.equal(stopped.commands.filter(item => item.command === "FILL_PROMPT").length, 1);
  assert.ok(stopped.commands.some(item => item.command === "CANCEL_PENDING_FILL" && item.payload.expectedPageKey === "chat"));
  assert.match(stopped.node("notice").textContent, /已停止/);

  const timedOut = await panelFixture(null, { long: true, attachmentFails: true, chunkSends: true, timeoutReply: true });
  await bindHistory(timedOut);
  timedOut.node("inject-handoff").click();
  await timedOut.pause();
  timedOut.node("send-transcript-chunks").click();
  await timedOut.pause();
  assert.equal(timedOut.commands.filter(item => item.command === "FILL_PROMPT").length, 1);
  assert.match(timedOut.node("notice").textContent, /超时/);
}

async function checkFreshWorkspace() {
  const panel = await panelFixture(null, { chunkSends: true });
  assert.equal(panel.node("recent-workspaces").children[0].value, "C:/recent");
  assert.equal(panel.node("new-workspace-path").value, "C:/recent");
  assert.equal(panel.node("new-session-inject").disabled, false);
  assert.equal(panel.node("new-session-bind").disabled, false);
  assert.equal(panel.node("pick-workspace").disabled, false);

  panel.node("new-workspace-path").value = "";
  panel.node("new-workspace-path").emit("input");
  assert.equal(panel.node("new-session-inject").disabled, false, "Blank input must still allow one-click new session");
  panel.node("handoff-lang").value = "en";
  panel.node("new-workspace-form").emit("submit");
  await panel.pause();
  assert.deepEqual(panel.requests.find(item => item.path === "/api/workspace/select").body, {});
  const fills = () => panel.commands.filter(item => item.command === "FILL_PROMPT");
  assert.equal(fills()[0].payload.text, protocol.BOOTSTRAP_PROMPTS.en);
  assert.equal(fills()[0].payload.autoSend, true);
  assert.equal(fills()[0].payload.requireEmpty, true);
  assert.equal(fills()[0].payload.expectedPageKey, "chat");
  assert.equal(panel.node("thread").textContent, "—");
  assert.equal(panel.node("workspace").textContent, "C:/recent");

  panel.node("pick-workspace").click();
  await panel.pause();
  assert.equal(panel.node("new-workspace-path").value, "E:/picked-folder");
  panel.node("new-session-bind").click();
  await panel.pause();
  assert.deepEqual(panel.requests.filter(item => item.path === "/api/workspace/select").at(-1).body, { cwd: "E:/picked-folder" });
  assert.equal(fills().length, 1);

  const locked = await panelFixture("C:/locked", { locked: true, fillFails: true });
  assert.equal(locked.node("new-workspace-path").value, "C:/locked");
  assert.equal(locked.node("new-workspace-path").readOnly, true);
  assert.equal(locked.node("pick-workspace").disabled, true);
  assert.equal(locked.node("workspace-status").hidden, false);
  locked.node("new-workspace-form").emit("submit");
  await locked.pause();
  assert.deepEqual(locked.clipboard, [protocol.BOOTSTRAP_PROMPTS.zh]);

  const dshPanel = await panelFixture(null, { chunkSends: true });
  assert.equal(dshPanel.backends[0].checked, true);
  dshPanel.backends[1].emit("change");
  await dshPanel.pause();
  assert.deepEqual(dshPanel.requests.find(item => item.path === "/api/backend/select").body, { backend: "dsh" });
  assert.equal(dshPanel.backends[1].checked, true);
  assert.equal(dshPanel.node("run").textContent, "▶ Run in DeepSeek Harness");
  dshPanel.node("handoff-lang").value = "zh";
  dshPanel.node("new-workspace-form").emit("submit");
  await dshPanel.pause();
  const dshFill = dshPanel.commands.find(item => item.command === "FILL_PROMPT");
  assert.equal(dshFill.payload.text, protocol.DSH_BOOTSTRAP_PROMPTS.zh);
  assert.equal(dshFill.payload.autoSend, true);

  assert.deepEqual(protocol.parseCodexBlock("@dsh\nrun tests", "text"), { prompt: "run tests", options: {} });
  assert.deepEqual(protocol.parseCodexBlock("run tests", "dsh"), { prompt: "run tests", options: {} });
}

async function contentFixture(initialPath = "/app/chat", draft = "", attachmentMethod = null) {
  const location = { pathname: initialPath };
  let listener, onSend, now = 1, generating = false, userMessages = [], recurringScans = 0;
  const visible = { closest: () => null, getClientRects: () => [1] };
  const attachmentEvents = [];
  const chips = [];
  function handleAttachment(event, method) {
    attachmentEvents.push(event.type);
    const file = (event.clipboardData || event.dataTransfer)?.files[0] || fileInput.files?.[0];
    if (method === attachmentMethod && file) {
      assert.equal(file.name, "history.md");
      assert.equal(file.type, "text/markdown");
      assert.deepEqual(file.parts, ["# A transcript"]);
      if (method === "drop") composer.innerText = file.name;
      else chips.push(visible);
    }
  }
  const fileInput = { getClientRects: () => [], dispatchEvent(event) {
    handleAttachment(event, event.type === "change" ? "fileInput" : "fileInput-input");
  } };
  const composer = { innerText: "", dispatchEvent(event) {
    handleAttachment(event, event.type === "drop" ? "drop" : "drag");
  }, querySelectorAll(selector) {
    if (selector === "uploader-file-preview") return chips;
    if (selector.includes("input[type='file']")) return [fileInput];
    return [];
  } };
  class Editor {
    tagName = "TEXTAREA";
    get value() { return draft; }
    set value(text) { draft = text; }
    focus() {}
    dispatchEvent(event) { if (event.type === "paste") handleAttachment(event, "paste"); }
  }
  Object.assign(Editor.prototype, visible);
  Editor.prototype.closest = selector => selector.includes(".input-area-container") ? composer : null;
  const input = new Editor();
  const send = { ...visible, matches: () => false, click: () => onSend?.() };
  class Element {
    constructor(tagName, text) {
      Object.assign(this, visible, { nodeType: 1, tagName, childNodes: [{ nodeType: 3, textContent: text }] });
    }
    matches() { return false; }
    compareDocumentPosition() { return 4; }
    querySelector() { return null; }
  }
  runScript("content.js", {
    chrome: {
      runtime: {
        id: "fixture", getURL: file => file, sendMessage: async () => {},
        onMessage: { addListener: callback => { listener = callback; } },
      },
      storage: { local: { get: async () => ({}) } },
    },
    fetch: async () => Response.json(selectors),
    document: {
      body: {},
      addEventListener() {},
      querySelectorAll(selector) {
        if (selector === "textarea") return [input];
        if (selector === "button.send-button") return [send];
        if (selector === "button.stop-button" && generating) return [visible];
        if (selector === "user-query") return userMessages;
        return [];
      },
    },
    location, window: { addEventListener() {} },
    Node: { ELEMENT_NODE: 1, TEXT_NODE: 3, DOCUMENT_POSITION_FOLLOWING: 4 },
    performance: { now: () => now },
    MutationObserver: class { observe() {} },
    HTMLTextAreaElement: Editor, Event: class { constructor(type) { this.type = type; } }, InputEvent: class {},
    File: class { constructor(parts, name, { type }) { Object.assign(this, { parts: Array.from(parts), name, type }); } },
    DataTransfer: class {
      files = [];
      items = { add: file => this.files.push(file) };
    },
    ClipboardEvent: class { constructor(type, options) { Object.assign(this, { type }, options); } },
    DragEvent: class { constructor(type, options) { Object.assign(this, { type }, options); } },
    getComputedStyle: () => ({ visibility: "visible", opacity: "1" }),
    clearTimeout() {},
    setTimeout(callback, delay) { queueMicrotask(() => { now += delay; callback(); }); },
    setInterval() { recurringScans += 1; },
  });
  const command = message => new Promise(resolve => listener(message, { id: "fixture" }, resolve));
  const { pageKey } = await command({ type: "GET_PAGE_STATUS" });
  return {
    attach: (options = {}) => command({ type: "ATTACH_FILE", filename: "history.md", content: "# A transcript",
      promptText: "Review the attachment", expectedPageKey: pageKey, ...options }),
    attachmentEvents,
    fill: (options = {}) => command({ type: "FILL_PROMPT", text: "Receipt", autoSend: true, requireEmpty: true, ...options }),
    recurring: () => recurringScans, draft: () => draft,
    onSend: callback => { onSend = callback; },
    next: ({ path, text, busy }) => {
      draft = "";
      generating = Boolean(busy);
      if (path) location.pathname = path;
      if (text) userMessages = [new Element("USER-QUERY", text)];
    },
  };
}

async function checkContent() {
  const protectedDraft = await contentFixture("/app/chat", "Unsaved text");
  const rejected = await protectedDraft.fill();
  assert.equal(rejected.reason, "draft_not_empty");
  assert.equal(rejected.filled, false);
  assert.equal(protectedDraft.draft(), "Unsaved text");
  assert.equal(protectedDraft.recurring(), 0);

  const emptied = await contentFixture();
  emptied.onSend(() => emptied.next({}));
  assert.equal((await emptied.fill()).sent, false, "An empty input alone does not establish submission");

  const wrongRoute = await contentFixture("/app");
  wrongRoute.onSend(() => wrongRoute.next({ path: "/app/other", busy: true, text: "An old message" }));
  assert.equal((await wrongRoute.fill()).sent, false, "Unrelated navigation must not confirm sending");

  const expectedRoute = await contentFixture("/app");
  expectedRoute.onSend(() => expectedRoute.next({ path: "/app/new", text: "Receipt" }));
  assert.equal((await expectedRoute.fill()).sent, true, "A visible matching message can confirm a new chat");

  const generated = await contentFixture();
  generated.onSend(() => generated.next({ busy: true }));
  assert.equal((await generated.fill()).sent, true);

  for (const [method, events] of [
    ["fileInput", ["input", "change"]],
    ["paste", ["input", "change", "paste"]],
    ["drop", ["input", "change", "paste", "dragenter", "dragover", "drop"]],
    [null, ["input", "change", "paste", "dragenter", "dragover", "drop"]],
  ]) {
    const attachment = await contentFixture("/app/chat", "", method);
    attachment.onSend(() => assert.fail("Attachment must not submit the prompt"));
    const result = await attachment.attach();
    assert.equal(result.ok, true);
    assert.equal(result.attached, Boolean(method));
    assert.equal(result.method, method);
    assert.equal(result.filled, true);
    assert.equal(result.fillReason, null);
    assert.equal(attachment.draft(), "Review the attachment");
    assert.deepEqual(attachment.attachmentEvents, events);
  }
  const wrongPage = await contentFixture();
  assert.equal((await wrongPage.attach({ expectedPageKey: "old" })).ok, false);
  assert.deepEqual(wrongPage.attachmentEvents, []);
}

async function checkAttachmentRelay() {
  let onMessage;
  const sent = [];
  const routes = new Map([[7, "https://gemini.google.com/app"], [8, "https://example.org/"]]);
  const event = { addListener() {} };
  const extensionURL = "chrome-extension://fixture/";
  runScript("background.js", { chrome: {
    sidePanel: { setPanelBehavior: async () => {} },
    action: { setBadgeText: async () => {} },
    runtime: {
      getURL: path => extensionURL + path, onInstalled: event, onStartup: event, onConnect: event,
      onMessage: { addListener: listener => { onMessage = listener; } },
    },
    tabs: {
      onActivated: event, onUpdated: event, onRemoved: event,
      get: async id => ({ id, url: routes.get(id), windowId: 3 }),
      sendMessage: async (tabId, payload, { frameId }) => {
        sent.push({ tabId, payload, frameId });
        return { ok: true, attached: true };
      },
    },
  } });
  const message = { type: "GCB_RELAY", command: "ATTACH_FILE", tabId: 7,
    payload: { expectedPageKey: "chat", filename: "history.md", content: "History" } };
  const panel = { url: extensionURL + "sidepanel.html" };
  assert.equal(onMessage(message, { url: routes.get(7) }, () => assert.fail("Page cannot request a relay")), false);
  const disallowed = await new Promise(resolve => onMessage({ ...message, tabId: 8 }, panel, resolve));
  assert.equal(disallowed.ok, false);
  assert.equal(sent.length, 0);
  const uploaded = await new Promise(resolve => onMessage(message, panel, resolve));
  assert.equal(uploaded.attached, true);
  assert.equal(uploaded.tabId, 7);
  assert.equal(sent[0].frameId, 0);
  assert.equal(sent[0].payload.type, "ATTACH_FILE");
  assert.equal(sent[0].payload.expectedPageKey, "chat");
  assert.equal(sent[0].payload.content, "History");
}

(async () => {
  await checkPanel();
  await checkSessionPicker();
  await checkTranscriptHandoff();
  await checkFreshWorkspace();
  await checkContent();
  await checkAttachmentRelay();
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
