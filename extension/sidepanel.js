(() => {
  "use strict";

  const { BOOTSTRAP_PROMPTS, bootstrapPrompt, readSSE, splitTranscriptChunks } = globalThis.GCBProtocol;
  const byId = id => document.getElementById(id);
  const DEFAULT_URL = "http://127.0.0.1:8765";
  const REPLY_TIMEOUT_MS = 180000;
  const EVENT_TYPES = ["snapshot", "session_attached", "task_started", "task_progress", "task_log", "thread_updated", "thread_reset", "task_finished"];
  const clientId = crypto.randomUUID();
  const queue = [];
  const history = new Map();
  let windowId;
  let page = null;
  let pageRequest = 0;
  let settings = { url: DEFAULT_URL, token: "", reconnect: false };
  let mode = "semi";
  let maxTurns = 5;
  let pauseOnFailure = true;
  let turns = 0;
  let automating = false;
  let autoTarget = null;
  let autoEpoch = 0;
  let armedSince = Infinity;
  let checkingAuto = false;
  let transport = "offline";
  let connectionVersion = 0;
  let snapshotNumber = 0;
  let stream;
  let retryTimer;
  let retryDelay = 1000;
  let port;
  let lastBadge;
  let listenersReady = false;
  let info = {};
  let busy = false;
  let selection = null;
  let run = null;
  let lastReceipt = null;
  let sessionRequest = 0;
  let sessionSearchTimer;
  let switchingSession = false;
  let sessionButtons = [];
  let handoffRun = null;
  let transcriptFallback = null;

  function show(message, kind = "info") {
    const notice = byId("notice");
    notice.textContent = message;
    notice.dataset.kind = kind;
    notice.hidden = !message;
  }

  function badge(text) {
    if (text === lastBadge) return;
    try {
      if (!port) {
        const channel = chrome.runtime.connect({ name: "gcb-panel" });
        port = channel;
        channel.onMessage.addListener(message => {
          if (message.type === "GCB_PAGE_EVENT") onPageEvent(message);
        });
        channel.onDisconnect.addListener(() => {
          if (port === channel) {
            port = null;
            lastBadge = undefined;
          }
        });
      }
      port.postMessage({ badge: text, windowId, ready: listenersReady });
      lastBadge = text;
    } catch {
      port = null;
    }
  }

  const activeBackend = () => info.backend === "dsh" ? "dsh" : "codex";
  const backendLabel = (name = activeBackend()) => name === "dsh" ? "DeepSeek Harness" : "Codex";

  function render() {
    const status = transport === "connected" && busy ? "running" : transport;
    const labels = { offline: "Disconnected", connecting: "Connecting", connected: "Connected", running: "Running", error: "Error" };
    byId("connection-status").dataset.state = status;
    byId("connection-label").textContent = labels[status];
    badge({ connected: "ON", running: "RUN", error: "ERR" }[status] || "");

    const backend = activeBackend();
    const label = backendLabel(backend);
    const cliVersion = backend === "dsh" ? info.dsh_version : info.codex_version;
    for (const [id, value] of [
      ["workspace", info.cwd], ["branch", info.git_branch], ["codex-version", cliVersion], ["thread", info.thread_id],
      ["session-title", info.active_session?.title],
    ]) {
      byId(id).textContent = (id === "thread" ? value?.slice(0, backend === "dsh" ? 16 : 8) : value) || "—";
      byId(id).title = value || "";
    }
    if (byId("session-label")) byId("session-label").textContent = label + " session";
    if (byId("cli-label")) byId("cli-label").textContent = backend === "dsh" ? "DeepSeek Harness" : "Codex CLI";
    if (byId("sessions-summary")) byId("sessions-summary").textContent = label + " 会话接力";
    const connected = transport === "connected";
    const hasSession = connected && Boolean(info.active_session);
    const bindingDisabled = !connected || busy || Boolean(run) || switchingSession || Boolean(handoffRun);
    for (const input of document.querySelectorAll("input[name='backend']")) {
      const available = info.backends ? Boolean(info.backends[input.value]?.available) : input.value === "codex";
      input.checked = input.value === backend;
      input.disabled = bindingDisabled || !available;
    }
    const workspace = byId("new-workspace-path");
    workspace.readOnly = Boolean(info.cwd_locked);
    workspace.disabled = !connected || switchingSession;
    for (const id of ["new-session-inject", "new-session-bind"]) {
      byId(id).disabled = bindingDisabled;
    }
    if (byId("pick-workspace")) {
      byId("pick-workspace").disabled = bindingDisabled || Boolean(info.cwd_locked);
    }
    byId("workspace-status").hidden = !connected || !info.cwd_locked;
    byId("workspace-status").textContent = info.cwd_locked ? "Bridge 已锁定此目录。" : "";
    byId("workspace-unbound").hidden = !connected || Boolean(info.cwd);
    byId("inject-handoff").disabled = !hasSession || switchingSession || Boolean(handoffRun);
    byId("handoff-mode").disabled = byId("handoff-lang").disabled = switchingSession || Boolean(handoffRun);
    byId("handoff-fallback").hidden = !hasSession;
    byId("download-transcript").disabled = !hasSession || switchingSession || Boolean(handoffRun);
    const fallback = hasSession && transcriptFallback;
    byId("handoff-fallback-status").hidden = byId("send-transcript-chunks").hidden = !fallback;
    byId("handoff-fallback-status").textContent = fallback ? "附件挂载未获确认。可下载后拖入 Gemini，或发送分段历史。" : "";
    byId("send-transcript-chunks").disabled = bindingDisabled;
    if (fallback) byId("send-transcript-chunks").textContent = "多轮分段自动发送（共 " + fallback.chunks.length + " 段）";
    byId("sessions-refresh").disabled = !connected;
    for (const { button, available } of sessionButtons) button.disabled = bindingDisabled || !available;
    byId("disconnect").disabled = !settings.reconnect;
    byId("reset-thread").disabled = bindingDisabled || !info.thread_id;
    byId("run").textContent = selection?.options?.read_files ? "📖 读取文件并回传 Gemini" : ("▶ Run in " + label);
    byId("run").disabled = bindingDisabled || !info.cwd || !byId("prompt").value.trim();
    byId("skip").disabled = !selection && !byId("prompt").value.trim();
    byId("queue-count").hidden = !selection && !queue.length;
    byId("queue-count").textContent = (queue.length + (selection ? 1 : 0)) + " queued";
    byId("auto-options").hidden = byId("turn-counter").hidden = mode !== "full";
    byId("turn-counter").textContent = "Turn " + turns + " / " + maxTurns;
    byId("resume-auto").hidden = automating;
    byId("page-status").textContent = page?.ok ?
      (page.hasInput ? "Gemini tab ready" : "Gemini tab found · input unavailable") :
      (page?.reason || "Looking for a Gemini tab…");
    byId("page-status").title = autoTarget ? "Full-Auto is bound to the Gemini conversation where it was enabled." : "";
    for (const id of ["fill-receipt", "send-receipt", "copy-receipt"]) byId(id).disabled = !lastReceipt;
    byId("view-diff").disabled = transport !== "connected" && byId("diff-panel").hidden;
  }

  function log(message, kind = "log") {
    if (!message) return;
    const list = byId("logs");
    const follow = list.scrollHeight - list.scrollTop - list.clientHeight < 26;
    const line = document.createElement("div");
    line.dataset.kind = kind;
    line.textContent = "[" + new Date().toLocaleTimeString() + "] " + String(message).slice(0, 5000);
    list.append(line);
    while (list.childElementCount > 300) list.firstElementChild.remove();
    if (follow) list.scrollTop = list.scrollHeight;
  }

  function setReceipt(task) {
    if (!task?.receipt) return;
    lastReceipt = task;
    byId("receipt").textContent = task.receipt;
  }

  function targetOf(data) {
    return data?.pageKey && Number.isInteger(data.tabId) ? { tabId: data.tabId, pageKey: data.pageKey } : null;
  }

  function sameTarget(first, second) {
    return Boolean(first && second && first.tabId === second.tabId && first.pageKey === second.pageKey);
  }

  function isNewChatTransition(previous, next) {
    if (!previous || !next || previous.tabId !== next.tabId) return false;
    const prevKey = String(previous.pageKey || "");
    const nextKey = String(next.pageKey || "");
    if (!prevKey || !nextKey || prevKey === nextKey) return false;
    const match = prevKey.match(/^([^/]+)((?:\/u\/\d+)?\/app)\/?$/);
    if (!match) return false;
    return nextKey.startsWith(match[1] + match[2] + "/");
  }

  function sameBlock(first, second) {
    return sameTarget(first, second) && Boolean(first.blockId) && first.blockId === second.blockId;
  }

  async function relay(command, payload = {}, target = null) {
    const result = await chrome.runtime.sendMessage({
      type: "GCB_RELAY", command, windowId, tabId: target?.tabId,
      payload: { ...payload, expectedPageKey: target?.pageKey },
    });
    return result || { ok: false, reason: "The Gemini page is unavailable." };
  }

  async function refreshPage() {
    const request = ++pageRequest;
    const result = await relay("GET_PAGE_STATUS").catch(error => ({ ok: false, reason: error.message }));
    if (request === pageRequest) {
      page = result;
      render();
    }
    return result;
  }

  function paintTask(candidate, state) {
    if (candidate) {
      void relay("UPDATE_BLOCK_STATE", { hash: candidate.hash, blockId: candidate.blockId, state }, candidate)
        .catch(() => {});
    }
  }

  function setComposer(candidate) {
    selection = candidate;
    byId("prompt").closest(".composer").toggleAttribute("data-review", Boolean(candidate?.review));
    byId("prompt").value = candidate?.prompt || "";
    byId("new-thread").checked = Boolean(candidate?.options.new_thread);
    byId("sandbox").value = candidate?.options.sandbox || "";
    const labels = [candidate?.options.model, candidate?.options.effort].filter(Boolean);
    byId("task-options").textContent = labels.join(" · ");
    byId("task-options").hidden = !labels.length;
  }

  function promote() {
    if (!selection && !byId("prompt").value.trim() && queue.length) setComposer(queue.shift());
    render();
  }

  function stage(candidate) {
    if (sameBlock(selection, candidate) || queue.some(item => sameBlock(item, candidate)) ||
        sameBlock(run?.candidate, candidate)) return;
    queue.push(candidate);
    promote();
  }

  function removeQueuedBlock(candidate) {
    for (let index = queue.length - 1; index >= 0; index -= 1) {
      if (sameBlock(queue[index], candidate)) queue.splice(index, 1);
    }
  }

  function preview(candidate) {
    removeQueuedBlock(candidate);
    const draft = byId("prompt").value;
    if (draft.trim() && !sameBlock(selection, candidate)) {
      queue.unshift({ ...selection, prompt: draft, options: composerOptions(), autoEpoch: null });
    }
    setComposer({
      ...candidate, autoEpoch: null, review: true,
      ...(sameBlock(selection, candidate) && draft.trim() ? { prompt: draft, options: composerOptions() } : {}),
    });
    show("Review this Gemini task, then click Run in Codex to execute it.");
    byId("prompt").focus();
    render();
  }

  function skip() {
    paintTask(selection, "skipped");
    setComposer(null);
    promote();
    void dispatchNext();
  }

  function pause(message, kind = "info") {
    automating = false;
    autoEpoch += 1;
    armedSince = Infinity;
    if (autoTarget) void relay("CANCEL_PENDING_FILL", {}, autoTarget).catch(() => {});
    show(message, kind);
    render();
  }

  async function arm() {
    const epoch = ++autoEpoch;
    automating = false;
    if (handoffRun) {
      pause("Wait for the session handoff to finish before enabling Full-Auto.", "error");
      return;
    }
    if (!info.cwd) {
      pause("Select a Codex session or workspace before enabling Full-Auto.", "error");
      return;
    }
    if (turns >= maxTurns) {
      pause("Reset the turn counter to start another Full-Auto loop.");
      return;
    }
    const target = targetOf(await refreshPage());
    if (epoch !== autoEpoch || mode !== "full") return;
    if (!target) {
      pause("Open Gemini in this browser window before enabling Full-Auto.", "error");
      return;
    }
    autoTarget = target;
    automating = true;
    armedSince = performance.timeOrigin + performance.now();
    show("Full-Auto is bound to this Gemini conversation. New tasks from this chat can run automatically.");
    render();
    void dispatchNext();
  }

  function changeMode(next) {
    const previous = autoTarget || run?.target;
    mode = next;
    automating = false;
    autoTarget = null;
    autoEpoch += 1;
    armedSince = Infinity;
    for (const input of document.querySelectorAll("input[name='mode']")) {
      input.checked = input.value === next;
    }
    if (previous) void relay("CANCEL_PENDING_FILL", {}, previous).catch(() => {});
    if (next === "full") void arm();
    else show("");
    render();
  }

  function normalizeURL(text) {
    const url = new URL(text.trim());
    if (url.protocol !== "http:" || !["127.0.0.1", "localhost"].includes(url.hostname) ||
        url.pathname !== "/" || url.username || url.password || url.search || url.hash) {
      throw new Error("Enter an HTTP loopback Bridge URL with no path, such as " + DEFAULT_URL + ".");
    }
    return url.origin;
  }

  async function api(path, method = "GET", body, timeoutMs = 10000) {
    const response = await fetch(settings.url + path, {
      method,
      headers: {
        Authorization: "Bearer " + settings.token,
        ...(body === undefined ? {} : { "Content-Type": "application/json" }),
      },
      body: body === undefined ? undefined : JSON.stringify(body),
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(timeoutMs),
    });
    const data = await response.json();
    if (!response.ok) {
      const error = new Error(data.error || "Bridge returned HTTP " + response.status + ".");
      error.status = response.status;
      throw error;
    }
    return data;
  }

  function closeStream() {
    clearTimeout(retryTimer);
    stream?.abort();
    stream = undefined;
  }

  function retry(version, reason) {
    if (version !== connectionVersion || !settings.reconnect) return;
    closeStream();
    cancelHandoff();
    transport = "error";
    show(reason + " Reconnecting in " + (retryDelay / 1000) + "s.", "error");
    retryTimer = setTimeout(() => void connect(version), retryDelay);
    retryDelay = Math.min(30000, retryDelay * 2);
    render();
  }

  async function connect(version) {
    if (version !== connectionVersion) return;
    closeStream();
    const controller = new AbortController();
    stream = controller;
    transport = "connecting";
    render();
    let deadline;
    function watch(milliseconds) {
      clearTimeout(deadline);
      deadline = setTimeout(() => controller.abort(), milliseconds);
    }
    watch(20000);
    try {
      const response = await fetch(settings.url + "/api/events", {
        headers: { Authorization: "Bearer " + settings.token, Accept: "text/event-stream" },
        signal: controller.signal, cache: "no-store", redirect: "error",
      });
      if (!response.ok) {
        const data = await response.json();
        const error = new Error(data.error || "Bridge returned HTTP " + response.status + ".");
        error.status = response.status;
        throw error;
      }
      if (!response.body || !response.headers.get("Content-Type")?.startsWith("text/event-stream")) {
        throw new Error("Bridge did not return an event stream.");
      }
      await readSSE(response.body, (type, data) => {
        if (stream !== controller || !EVENT_TYPES.includes(type)) return;
        try {
          applyEvent(type, JSON.parse(data));
        } catch (error) {
          log(error.message, "error");
        }
      }, () => watch(45000));
      if (stream === controller) retry(version, "Bridge event stream disconnected.");
    } catch (error) {
      if (stream !== controller || version !== connectionVersion) return;
      if (error.status === 401 || error.status === 403) {
        closeStream();
        transport = "error";
        byId("connection-settings").open = true;
        show(error.message + " Check the URL and pairing token.", "error");
        render();
      } else {
        retry(version, "Could not reach the Bridge.");
      }
    } finally {
      clearTimeout(deadline);
    }
  }

  function invalidateConnection(clearQueue = false) {
    connectionVersion += 1;
    closeStream();
    cancelHandoff();
    transcriptFallback = null;
    if (mode === "full") changeMode("semi");
    else if (run?.target) void relay("CANCEL_PENDING_FILL", {}, run.target).catch(() => {});
    busy = false;
    info = {};
    run = null;
    sessionRequest += 1;
    switchingSession = false;
    sessionButtons = [];
    byId("sessions-list").replaceChildren();
    byId("sessions-status").textContent = "";
    byId("recent-workspaces").replaceChildren();
    byId("new-workspace-path").value = "";
    if (clearQueue) {
      queue.length = 0;
      setComposer(null);
      turns = 0;
    }
    retryDelay = 1000;
    history.clear();
    lastReceipt = null;
    byId("receipt").textContent = "The task receipt will appear here.";
    byId("logs").replaceChildren();
    collapseDiff();
    renderHistory();
  }

  async function saveConnection(event) {
    event.preventDefault();
    const url = normalizeURL(byId("bridge-url").value);
    const token = byId("pairing-token").value.trim();
    if (!token || !/^[!-~]+$/.test(token)) throw new Error("Enter the pairing token printed by the Bridge.");
    if (settings.url !== url || settings.token !== token) invalidateConnection(true);
    else {
      connectionVersion += 1;
      closeStream();
      retryDelay = 1000;
    }
    settings = { url, token, reconnect: true };
    byId("bridge-url").value = url;
    await chrome.storage.local.set({ bridgeConnection: settings });
    await connect(connectionVersion);
  }

  async function disconnect() {
    invalidateConnection();
    settings.reconnect = false;
    transport = "offline";
    await chrome.storage.local.set({ bridgeConnection: settings });
    show("Bridge disconnected.");
    render();
  }

  function ownerOf(task) {
    if (!run || !task) return null;
    const matches = run.taskId ? task.task_id === run.taskId :
      task.source?.client_id === clientId && task.source.run_id === run.id;
    return matches ? run : null;
  }

  function acceptTask(task) {
    const current = ownerOf(task);
    if (!current) return;
    if (current.taskId === task.task_id) {
      if (current.cancelOnStart) void cancelRun(current);
      return;
    }
    current.taskId = task.task_id;
    paintTask(current.candidate, "running");
    consume(current);
    if (current.cancelOnStart) void cancelRun(current);
  }

  function consume(current) {
    removeQueuedBlock(current.candidate);
    if ((current.candidate && selection === current.candidate) || sameBlock(selection, current.candidate) ||
        (!selection && !current.candidate && byId("prompt").value.trim() === current.prompt)) {
      setComposer(null);
    }
    promote();
  }

  function applyEvent(type, data) {
    if (type === "snapshot") {
      snapshotNumber += 1;
      transport = "connected";
      applyBinding(data);
      retryDelay = 1000;
      byId("connection-settings").open = false;
      if (!info.cwd && !byId("sessions-picker").open) openSessions();
      else if (byId("sessions-picker").open) void refreshSessions();
      if (!run && mode === "manual" && !switchingSession) show("");
      void refreshWorkspaces();
      acceptTask(data.current_task);
      void refreshHistory(true);
    } else if (type === "session_attached") {
      applyBinding(data.info);
      void refreshWorkspaces();
      if (byId("sessions-picker").open) void refreshSessions();
      void refreshHistory(true);
    } else if (type === "task_started") {
      busy = true;
      info.current_task = data.task;
      byId("logs").replaceChildren();
      log(data.task?.prompt || "Codex task started.", "start");
      acceptTask(data.task);
    } else if (type === "task_progress" || type === "task_log") {
      if (data.task_id !== info.current_task?.task_id) return;
      const code = data.exit_code == null ? "" : " · exit " + data.exit_code;
      log((data.message || data.type || type) + code, type === "task_log" ? "log" : "progress");
      if (data.aggregated_output && data.type === "item.completed") log(data.aggregated_output);
    } else if (type === "thread_updated" || type === "thread_reset") {
      if (info.active_session?.id !== data.active_session?.id) {
        cancelHandoff();
        transcriptFallback = null;
      }
      info.thread_id = data.thread_id;
      info.thread_sandbox = data.thread_sandbox || null;
      info.active_session = data.active_session || null;
    } else if (type === "task_finished") {
      if (info.current_task?.task_id === data.task_id || !info.current_task) {
        busy = false;
        info.current_task = null;
      }
      void finishTask({
        ...data.task, task_id: data.task_id, status: data.status, receipt: data.receipt,
        artifacts_meta: data.artifacts_meta ?? data.task?.artifacts_meta ?? null,
      }).catch(error => show(error.message, "error"));
    }
    render();
  }

  async function submit(prompt, options, candidate, requireAuto = false) {
    if (run || busy || switchingSession || handoffRun || transport !== "connected" || !info.cwd || !prompt.trim()) return false;
    const target = targetOf(candidate) || (mode === "full" ? autoTarget : targetOf(page));
    const current = {
      id: crypto.randomUUID(), candidate, target, mode, epoch: autoEpoch, prompt,
      taskId: null, pending: true, cancelOnStart: false, settled: false, snapshotNumber,
    };
    if (requireAuto && !autoEligible(candidate)) return false;
    run = current;
    render();
    try {
      const result = await api("/api/tasks", "POST", {
        prompt, ...options, binding_id: info.binding_id,
        source: {
          kind: "gemini-codex-bridge", client_id: clientId, run_id: current.id,
          ...target, blockId: candidate?.blockId, task_hash: candidate?.hash,
        },
      });
      if (run !== current) return current.settled;
      current.pending = false;
      acceptTask(result.task);
      if (!current.settled) {
        busy = true;
        info.current_task = result.task;
      }
      if (snapshotNumber !== current.snapshotNumber) void refreshHistory(true);
      return true;
    } catch (error) {
      if (run !== current || current.settled) return current.settled;
      current.pending = false;
      if (error.status) {
        run = null;
        show(error.message, "error");
        if (mode === "full" && automating) pause(error.message, "error");
        if (error.status === 409) void refreshBinding();
        return false;
      } else {
        show("Task acceptance is uncertain. Checking Bridge history before allowing another run.", "error");
        retry(connectionVersion, "Task acceptance is uncertain.");
        return true;
      }
    } finally {
      render();
    }
  }

  function composerOptions() {
    const options = { ...(selection?.options || {}), new_thread: byId("new-thread").checked };
    if (byId("sandbox").value) options.sandbox = byId("sandbox").value;
    else delete options.sandbox;
    return options;
  }

  function runComposer() {
    return submit(byId("prompt").value.trim(), composerOptions(), selection);
  }

  function autoEligible(candidate) {
    return mode === "full" && automating && candidate?.autoEpoch === autoEpoch && sameTarget(candidate, autoTarget);
  }

  async function dispatchNext() {
    if (checkingAuto || mode !== "full" || !automating || turns >= maxTurns || run || busy ||
        handoffRun || transport !== "connected") return;
    const candidate = autoEligible(selection) ? selection : queue.find(autoEligible);
    if (!candidate) return;
    const epoch = autoEpoch;
    checkingAuto = true;
    try {
      const status = await relay("GET_PAGE_STATUS", {}, autoTarget);
      if (epoch !== autoEpoch || !autoEligible(candidate) ||
          (selection !== candidate && !queue.includes(candidate))) return;
      if (!status.ok || !sameTarget(targetOf(status), autoTarget)) {
        pause("The bound Gemini conversation is unavailable or changed. Resume Full-Auto to bind it again.", "error");
        return;
      }
      if (selection === candidate) await submit(byId("prompt").value.trim(), composerOptions(), candidate, true);
      else await submit(candidate.prompt, candidate.options, candidate, true);
    } catch (error) {
      if (epoch === autoEpoch) pause("Could not verify the bound Gemini conversation: " + error.message, "error");
    } finally {
      checkingAuto = false;
      if (!autoEligible(candidate) || (selection !== candidate && !queue.includes(candidate))) void dispatchNext();
    }
  }

  async function fill(text, autoSend, target = null, requireEmpty = false, extra = {}) {
    const result = await relay("FILL_PROMPT", { text, autoSend, requireEmpty, ...extra }, target);
    if (result.reason === "draft_not_empty") {
      throw new Error("Gemini has an unsent draft. Review or send it before resuming automation.");
    }
    if (!result.ok || (autoSend && !result.sent)) throw new Error(result.reason || "Gemini did not confirm submission.");
    return result;
  }

  const BATCH_GAP_MS = 2000;

  async function pauseBetweenBatches(isActive, ms = BATCH_GAP_MS) {
    const deadline = performance.now() + ms;
    while (isActive() && performance.now() < deadline) {
      await new Promise(resolve => setTimeout(resolve, Math.min(200, Math.max(0, deadline - performance.now()))));
    }
  }

  async function waitForGeminiReply(target, previousCount, isActive) {
    const deadline = performance.now() + REPLY_TIMEOUT_MS;
    let generating = false;
    let liveTarget = target;
    while (isActive() && performance.now() < deadline) {
      const status = await relay("GET_PAGE_STATUS", {}, { tabId: liveTarget.tabId }).catch(() => ({ ok: false }));
      if (!isActive()) return { ok: false, target: liveTarget };
      const currentTarget = targetOf(status);
      if (!status.ok) return { ok: false, target: liveTarget };
      if (isNewChatTransition(liveTarget, currentTarget)) liveTarget = currentTarget;
      else if (!sameTarget(currentTarget, liveTarget)) return { ok: false, target: liveTarget };
      if (status.generating) generating = true;
      else if (generating || (status.responseCount > previousCount && status.responseSettled)) {
        return { ok: true, target: liveTarget };
      }
      await new Promise(resolve => setTimeout(resolve, 350));
    }
    return { ok: false, target: liveTarget };
  }

  async function attachTaskArtifacts(task, target, isActive = () => true) {
    if (!task?.task_id || !task?.artifacts_meta || !target) return { attached: false, fileCount: 0, batches: 0, target };
    try {
      const artifacts = await api("/api/tasks/" + encodeURIComponent(task.task_id) + "/artifacts");
      if (!isActive()) return { attached: false, fileCount: 0, batches: 0, target };
      const rawFiles = Array.isArray(artifacts?.files) ? artifacts.files : [];
      const uploadList = rawFiles.length
        ? rawFiles.map(item => ({
            filename: item.filename, mimeType: item.mime_type || "text/plain", content: item.content,
          }))
        : (artifacts?.content && artifacts?.filename
            ? [{ filename: artifacts.filename, mimeType: artifacts.mime_type || "text/markdown", content: artifacts.content }]
            : []);
      if (!uploadList.length) return { attached: false, fileCount: 0, batches: 0, target };

      const batchSize = Math.max(1, Math.min(8, Number(artifacts?.batch_size) || 8));
      const batches = [];
      for (let i = 0; i < uploadList.length; i += batchSize) {
        batches.push(uploadList.slice(i, i + batchSize));
      }

      let liveTarget = target;
      if (batches.length > 1) {
        for (let i = 0; i < batches.length - 1; i += 1) {
          if (!isActive()) return { attached: false, fileCount: 0, batches: batches.length, target: liveTarget };
          const status = await relay("GET_PAGE_STATUS", {}, liveTarget).catch(() => ({ ok: false }));
          const prevCount = status.ok ? status.responseCount : 0;
          const batch = batches[i];
          show("正在分批回传产物文件（第 " + (i + 1) + "/" + batches.length + " 批，共 " + batch.length + " 个）…");
          const batchPrompt = "本轮新增/修改的文件超出单次上传数量限制，这是第 " + (i + 1) + "/" + batches.length +
            " 批产物文件（" + batch.length + " 个）。请先审阅这部分，如果没问题简单回复“已审阅第 " +
            (i + 1) + "/" + batches.length + " 批”即可，等后续批次与完整执行回执发完后再统一验收或派发下一步。";
          const res = await relay("ATTACH_FILE", {
            files: batch, promptText: batchPrompt, autoSend: true,
          }, liveTarget);
          if (!isActive()) return { attached: false, fileCount: 0, batches: batches.length, target: liveTarget };
          if (!res?.ok || !res?.attached || !res?.sent) {
            log("第 " + (i + 1) + "/" + batches.length + " 批产物文件自动发送未获确认，将直接发送执行回执。", "error");
            return { attached: false, fileCount: 0, batches: batches.length, target: liveTarget };
          }
          liveTarget = { tabId: liveTarget.tabId, pageKey: res.pageKey || liveTarget.pageKey };
          log("已发送第 " + (i + 1) + "/" + batches.length + " 批产物文件，等待 Gemini 审阅回复…", "success");
          const waitRes = await waitForGeminiReply(liveTarget, prevCount, isActive);
          liveTarget = waitRes.target || liveTarget;
          if (!waitRes.ok || !isActive()) {
            log("等待 Gemini 回复本批产物审阅超时或已中止。", "error");
            return { attached: false, fileCount: 0, batches: batches.length, target: liveTarget };
          }
          await pauseBetweenBatches(isActive);
          if (!isActive()) return { attached: false, fileCount: 0, batches: batches.length, target: liveTarget };
        }
      }

      const finalBatch = batches[batches.length - 1];
      const result = await relay("ATTACH_FILE", { files: finalBatch }, liveTarget);
      if (result?.ok && result?.attached) {
        log("已自动挂载 " + uploadList.length + " 个新增/修改产物文件" +
          (batches.length > 1 ? "（共分 " + batches.length + " 批）" : "") + "供 Gemini 检阅。", "success");
        return { attached: true, fileCount: uploadList.length, batches: batches.length, target: liveTarget };
      }
      log("产物附件未能自动挂载，将继续发送回执文本。");
    } catch (error) {
      log("产物附件获取/挂载失败（继续发送回执文本）：" + error.message, "error");
    }
    return { attached: false, fileCount: 0, batches: 0, target };
  }

  async function finishTask(task) {
    const previouslyFinished = history.has(task.task_id);
    const current = ownerOf(task);
    remember(task);
    if (!byId("history-view").hidden) renderHistory();
    if (!previouslyFinished || (current && !current.settled)) {
      setReceipt(task);
      log("Task " + task.status + ".", task.status === "ok" ? "success" : "error");
    }
    if (!current || current.settled) {
      render();
      void dispatchNext();
      return;
    }

    current.settled = true;
    consume(current);
    paintTask(current.candidate, task.status);
    try {
      if (current.mode !== mode || current.epoch !== autoEpoch || mode === "manual") return;
      if (mode === "full" && pauseOnFailure && task.status !== "ok") {
        pause("Full-Auto paused because " + backendLabel(task.backend) + " ended with " + task.status + ". Review the receipt before resuming.", "error");
        return;
      }
      const replyTarget = current.target || (mode === "semi" ? targetOf(await refreshPage()) : null);
      if (!replyTarget || !task.receipt) throw new Error("A Gemini conversation or receipt is unavailable.");
      if (mode === "full" && (!automating || !sameTarget(autoTarget, replyTarget))) return;
      const artRes = await attachTaskArtifacts(task, replyTarget, () => current.epoch === autoEpoch);
      if (current.epoch !== autoEpoch) return;
      const sendTarget = artRes.target || replyTarget;
      const sendTiming = artRes.attached ? { sendReadyTimeoutMs: 20000, sendConfirmMs: 20000 } : {};
      const result = await fill(task.receipt, true, sendTarget, true, sendTiming);
      if (current.epoch !== autoEpoch) return;
      if (mode === "full") {
        autoTarget = { tabId: sendTarget.tabId, pageKey: result.pageKey || sendTarget.pageKey };
        turns += 1;
        if (turns >= maxTurns) pause("Full-Auto stopped at the " + maxTurns + "-turn limit.");
        else show(artRes.attached ? "Receipt and " + artRes.fileCount + " artifact file(s) sent to Gemini. Waiting for review." : "Receipt sent to Gemini. Waiting for its next reply.");
      } else {
        show(artRes.attached
          ? "回执与 " + artRes.fileCount + " 个变更产物文件" + (artRes.batches > 1 ? "（分 " + artRes.batches + " 批）" : "") + "已自动发送给 Gemini，等待 Gemini 检阅并回复。"
          : "回执已自动发送给 Gemini，等待 Gemini 回复任务完成状态。");
        log(artRes.attached ? "回执与产物文件已自动发送给 Gemini。" : "回执已自动发送给 Gemini。", "success");
      }
    } catch (error) {
      if (current.epoch === autoEpoch) {
        if (mode === "full") pause(error.message, "error");
        else show(error.message, "error");
        log("自动回传 Gemini 失败：" + error.message, "error");
      }
    } finally {
      if (run === current) run = null;
      promote();
      void dispatchNext();
    }
  }

  async function stop() {
    const current = run;
    const stoppedHandoff = Boolean(handoffRun);
    cancelHandoff();
    changeMode("manual");
    if (current) current.cancelOnStart = true;
    show(stoppedHandoff ? "已停止交接操作。请检查 Gemini 中已发送的内容和草稿。" : "Automation stopped.");
    if (current) await cancelRun(current);
  }

  async function cancelRun(current) {
    if (run !== current || !current.taskId || current.settled || current.cancelRequested) return;
    current.cancelRequested = true;
    try {
      const result = await api("/api/tasks/cancel", "POST", { task_id: current.taskId });
      if (run === current && result.cancelled) show("Automation stopped. " + backendLabel() + " cancellation requested.");
    } catch (error) {
      current.cancelRequested = false;
      if (run === current) show("Automation stopped. Could not cancel " + backendLabel() + ": " + error.message, "error");
    }
  }

  function remember(task) {
    history.set(task.task_id, { ...history.get(task.task_id), ...task });
    if (history.size > 50) {
      const oldest = [...history.values()].sort((a, b) => (a.finished_at || "").localeCompare(b.finished_at || ""))[0];
      history.delete(oldest.task_id);
    }
  }

  async function refreshHistory(reconcile = false) {
    if (transport !== "connected") return;
    const version = connectionVersion;
    const binding = info.binding_id;
    const pendingRun = run;
    const submissionWasPending = pendingRun?.pending;
    try {
      const result = await api("/api/tasks");
      if (version !== connectionVersion || binding !== info.binding_id) return;
      const finished = result.history.find(task => ownerOf(task));
      if (finished) await finishTask(finished);
      if (version !== connectionVersion || binding !== info.binding_id) return;
      for (const task of [...result.history].reverse()) remember(task);
      if (ownerOf(result.current_task) && !run.settled) acceptTask(result.current_task);
      if (reconcile && !ownerOf(result.current_task) && run && run === pendingRun &&
          !submissionWasPending && !run.pending && !run.settled && !finished) {
        run = null;
        if (!info.current_task || info.current_task.task_id === pendingRun.taskId) {
          info.current_task = result.current_task;
          busy = Boolean(result.current_task);
        }
        paintTask(pendingRun.candidate, "interrupted");
        const message = "Bridge no longer has the interrupted task. Review the composer before submitting again.";
        if (mode === "full") pause(message, "error");
        else show(message, "error");
      }
      if (!lastReceipt && result.history[0]) setReceipt(result.history[0]);
      if (!byId("history-view").hidden) renderHistory();
      render();
      void dispatchNext();
    } catch (error) {
      if (version === connectionVersion) log("Could not retrieve task history: " + error.message, "error");
    }
  }

  function applyBinding(next) {
    if (info.binding_id && next.binding_id !== info.binding_id) {
      cancelHandoff();
      transcriptFallback = null;
      queue.length = 0;
      setComposer(null);
      turns = 0;
      if (mode === "full") changeMode("semi");
      history.clear();
      lastReceipt = null;
      byId("logs").replaceChildren();
      byId("receipt").textContent = "The task receipt will appear here.";
      collapseDiff();
      renderHistory();
    }
    info = next;
    const workspace = byId("new-workspace-path");
    const suggested = info.cwd || info.default_cwd;
    if (suggested && (info.cwd_locked || !workspace.value)) workspace.value = suggested;
    busy = Boolean(next.busy);
  }

  async function refreshBinding() {
    const version = connectionVersion;
    const snapshot = snapshotNumber;
    const binding = info.binding_id;
    try {
      const current = await api("/api/info");
      if (version !== connectionVersion || snapshot !== snapshotNumber || binding !== info.binding_id) return;
      applyBinding(current);
      render();
      await refreshHistory(true);
    } catch (error) {
      if (version === connectionVersion) show(error.message, "error");
    }
  }

  function openSessions(focus = false) {
    const picker = byId("sessions-picker");
    picker.open = true;
    if (focus) {
      picker.scrollIntoView?.({ block: "nearest" });
      byId("sessions-query").focus();
    }
    void refreshSessions();
  }

  function renderSessions(sessions) {
    const list = byId("sessions-list");
    sessionButtons = [];
    list.replaceChildren();
    for (const session of sessions) {
      const row = document.createElement("article");
      row.className = "session-row";
      row.toggleAttribute("data-unavailable", !session.cwd_exists);
      if (session.id === info.active_session?.id) row.setAttribute("aria-current", "true");
      const title = document.createElement("h3");
      title.textContent = session.title;
      title.title = session.id;
      const location = document.createElement("p");
      const path = (session.cwd || "").split(/[\\/]+/).filter(Boolean).slice(-2).join("/");
      location.textContent = [path || "工作目录未知", session.git_branch, session.cwd_exists ? "" : "目录不可用"]
        .filter(Boolean).join(" · ");
      location.title = session.cwd || "";
      const updated = document.createElement("p");
      updated.textContent = [session.updated_at ? new Date(session.updated_at).toLocaleString() : "时间未知",
        session.archived ? "已归档" : "", session.rollout_available === false ? "仅会话资料" : ""].filter(Boolean).join(" · ");
      const actions = document.createElement("div");
      actions.className = "actions";
      for (const [inject, label] of [[true, "接管并注入 Gemini"], [false, "仅绑定会话"]]) {
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = label;
        if (inject) button.className = "primary";
        button.addEventListener("click", safe(() => selectSession(session.id, inject)));
        sessionButtons.push({ button, available: session.cwd_exists });
        actions.append(button);
      }
      row.append(title, location, updated, actions);
      list.append(row);
    }
    render();
  }

  async function refreshSessions() {
    if (transport !== "connected") return;
    const request = ++sessionRequest;
    const version = connectionVersion;
    const status = byId("sessions-status");
    status.textContent = "正在读取本机 Codex 会话…";
    const filters = new URLSearchParams({
      q: byId("sessions-query").value.trim(),
      include_archived: byId("sessions-archived").checked ? "1" : "0",
      include_subagents: byId("sessions-subagents").checked ? "1" : "0",
    });
    try {
      const result = await api("/api/sessions?" + filters);
      if (request !== sessionRequest || version !== connectionVersion) return;
      renderSessions(result.sessions);
      const scope = result.cwd_locked ? "仅显示锁定目录的会话。 " : "";
      status.textContent = scope + (result.sessions.length ? "找到 " + result.sessions.length + " 个会话。" : "没有匹配的本机会话。");
    } catch (error) {
      if (request === sessionRequest && version === connectionVersion) status.textContent = error.message;
    }
  }

  const handoffLanguage = () => byId("handoff-lang").value === "en" ? "en" : "zh";

  async function refreshWorkspaces() {
    const version = connectionVersion;
    const binding = info.binding_id;
    try {
      const result = await api("/api/workspaces");
      if (version !== connectionVersion || binding !== info.binding_id) return;
      const list = byId("recent-workspaces");
      list.replaceChildren();
      for (const workspace of result.workspaces) {
        const option = document.createElement("option");
        option.value = workspace.cwd;
        if (workspace.git_branch) option.label = workspace.git_branch;
        list.append(option);
      }
      const input = byId("new-workspace-path");
      const suggested = result.cwd || result.workspaces[0]?.cwd || result.default_cwd;
      if (suggested && (info.cwd_locked || !input.value)) {
        input.value = suggested;
        render();
      }
    } catch (error) {
      if (version === connectionVersion && binding === info.binding_id) log(error.message, "error");
    }
  }

  async function fillOrCopy(text, target, current, successMessage, { autoSend = false, requireEmpty = false } = {}) {
    if (!current()) return;
    try {
      const liveTarget = target || targetOf(await refreshPage());
      if (!current()) return;
      if (!liveTarget) throw new Error("未找到 Gemini 标签页");
      const result = await relay("FILL_PROMPT", { text, autoSend, requireEmpty }, liveTarget);
      if (!current()) return;
      if (result.reason === "draft_not_empty") {
        throw new Error("Gemini 输入框已有未发送草稿，请先处理草稿。");
      }
      if (!result.ok || (autoSend && !result.sent)) {
        if (result.filled) {
          show("提示词已填入 Gemini 输入框，但未确认自动发送，请手动点发送。", "error");
          return;
        }
        throw new Error(result.reason || "Gemini 未确认写入。");
      }
      if (current()) show(successMessage);
    } catch (error) {
      if (!current()) return;
      await navigator.clipboard.writeText(text);
      if (current()) {
        show("自动填入未生效（" + error.message + "）。提示词已复制，请粘贴到 Gemini 后发送。", "error");
      }
    }
  }

  function cancelHandoff() {
    if (!handoffRun) return;
    handoffRun.cancelled = true;
    if (handoffRun.target) void relay("CANCEL_PENDING_FILL", {}, handoffRun.target).catch(() => {});
  }

  async function withHandoff(action, target = null) {
    const id = info.active_session?.id;
    if (!id || handoffRun || transport !== "connected") return;
    const version = connectionVersion;
    const binding = info.binding_id;
    const job = { id, lang: handoffLanguage(), target, cancelled: false };
    const current = () => !job.cancelled && version === connectionVersion && transport === "connected" &&
      binding === info.binding_id && id === info.active_session?.id;
    handoffRun = job;
    render();
    try {
      await action(job, current);
    } catch (error) {
      if (current()) throw error;
    } finally {
      handoffRun = null;
      render();
    }
  }

  function sessionExport(job, format, filesDir = "") {
    let url = "/api/sessions/" + encodeURIComponent(job.id) + "/" + format + "?lang=" + job.lang;
    if (format === "transcript" && filesDir) {
      url += "&files_dir=" + encodeURIComponent(filesDir);
    }
    return api(url);
  }

  let pendingHandoffConfirm = null;

  function updateHandoffDirBadge() {
    const badge = byId("handoff-dir-badge");
    if (!badge) return;
    const val = byId("handoff-files-dir")?.value.trim() || "";
    badge.textContent = val ? ("已指定：" + val) : "默认自动识别";
  }

  function hideHandoffDirConfirm() {
    pendingHandoffConfirm = null;
    const modal = byId("handoff-dir-modal");
    if (modal && modal.open && typeof modal.close === "function") modal.close();
  }

  function showHandoffDirConfirm(pending) {
    pendingHandoffConfirm = pending;
    const input = byId("handoff-files-dir");
    if (input && pending.detectedDir !== undefined) input.value = pending.detectedDir;
    const text = byId("handoff-dir-confirm-text");
    if (text) {
      if (pending.manualOpen) {
        text.textContent = "可手动输入或选择要随历史会话上传的本地目录（原工作区：" + (pending.sessionCwd || "—") + "）。留空则自动识别：";
      } else {
        const n = pending.fileCount;
        const b = pending.batchCount;
        text.textContent = "检测到会话可能操作了外部目录 " + pending.detectedDir +
          "（共 " + n + " 个文件" + (b > 1 ? "，分 " + b + " 批" : "") +
          "；原会话工作区：" + (pending.sessionCwd || "—") + "）。请确认或手动修改下方路径后继续：";
      }
    }
    const modal = byId("handoff-dir-modal");
    if (modal && typeof modal.showModal === "function") {
      if (!modal.open) modal.showModal();
    }
    if (!pending.manualOpen) show("检测到外部目标目录，请在弹窗中确认附件目录路径。");
  }

  function exportNote(data) {
    if (!data.rollout_available) return " 本地历史文件不可用，导出保留了可用的会话资料。";
    if (data.truncated) return " 导出已截断，详情见文档。";
    return "";
  }

  async function injectHandoff(target = null, overrideFilesDir = undefined) {
    hideHandoffDirConfirm();
    return withHandoff(async (job, current) => {
      const mode = byId("handoff-mode").value;
      job.target ||= targetOf(await refreshPage());
      if (!current()) return;
      show("正在读取历史会话…");
      const summary = mode === "summary";
      const manualDir = byId("handoff-files-dir")?.value.trim() || "";
      const requestedDir = overrideFilesDir !== undefined ? overrideFilesDir : manualDir;
      const data = await sessionExport(job, summary ? "handoff" : "transcript", summary ? "" : requestedDir);
      if (!current()) return;
      transcriptFallback = null;
      render();
      if (!summary && overrideFilesDir === undefined && !manualDir && data.workspace_context?.retargeted) {
        showHandoffDirConfirm({
          target: job.target,
          detectedDir: data.workspace_context.effective_cwd || "",
          sessionCwd: data.workspace_context.session_cwd || info.cwd || "",
          fileCount: (data.workspace_files || []).length,
          batchCount: data.workspace_context.batch_count || 1,
        });
        return;
      }
      if (summary || (mode !== "file" && data.inline_prompt)) {
        await fillOrCopy(summary ? data.handoff_prompt : data.inline_prompt, job.target, current,
          "请检查交接内容后手动发送。" + (summary ? "" : exportNote(data)));
        return;
      }
      const wsFiles = Array.isArray(data.workspace_files) ? data.workspace_files : [];
      const batchSize = Math.max(1, Math.min(8, Number(data.workspace_context?.batch_size) || 8));
      const transcriptFile = { filename: data.filename, mimeType: data.mime_type, content: data.content };
      const toUploadItem = item => ({
        filename: item.filename, mimeType: item.mime_type || "text/plain", content: item.content,
      });
      const batches = [];
      for (let index = 0; index < wsFiles.length; index += batchSize) {
        batches.push(wsFiles.slice(index, index + batchSize).map(toUploadItem));
      }
      if (!batches.length) batches.push([]);

      let result = {};
      if (job.target && batches.length > 1) {
        const zh = job.lang !== "en";
        for (let index = 0; index < batches.length - 1; index += 1) {
          const batch = batches[index];
          const status = await transcriptPageStatus(job);
          if (!current()) return;
          if (status.generating) throw new Error("Gemini 正在回复，请等待结束后再分批上传。");
          show("正在分批上传工作区文件（第 " + (index + 1) + "/" + batches.length + " 批，共 " + batch.length + " 个文件）…");
          const batchPrompt = zh
            ? ("工作区代码/文本文件第 " + (index + 1) + "/" + batches.length + " 批（" + batch.length + " 个独立附件）。请仅回复“已收到第 " + (index + 1) + "/" + batches.length + " 批”，等最后一批与完整会话历史发完后再开始分析。")
            : ("Workspace files batch " + (index + 1) + "/" + batches.length + " (" + batch.length + ' individual attachments). Reply only "Received batch ' + (index + 1) + "/" + batches.length + '" and wait for the final batch with the session history.');
          const batchRes = await relay("ATTACH_FILE", {
            files: batch, promptText: batchPrompt, autoSend: true,
          }, job.target).catch(error => ({ ok: false, reason: error.message }));
          if (!current()) return;
          if (!batchRes.ok || !batchRes.attached || !batchRes.sent) {
            const detail = batchRes.fillReason || batchRes.reason
              || (!batchRes.attached ? "未能把本批文件挂载到 Gemini 输入框" : "文件仍在上传中或发送按钮未就绪");
            throw new Error("第 " + (index + 1) + "/" + batches.length + " 批上传未获确认（" + detail + "），已停止后续批次。");
          }
          job.target = { tabId: job.target.tabId, pageKey: batchRes.pageKey || job.target.pageKey };
          show("已发送第 " + (index + 1) + "/" + batches.length + " 批工作区文件，等待 Gemini 确认…");
          await waitForTranscriptReply(job, current, status.responseCount);
          if (!current()) return;
          show("等待 2 秒后继续上传下一批文件…");
          await pauseBetweenBatches(current);
          if (!current()) return;
        }
      }

      const finalFiles = [...batches[batches.length - 1], transcriptFile];
      if (job.target) {
        if (wsFiles.length) {
          show("正在挂载" + (batches.length > 1 ? "最后一批工作区文件与" : "工作区独立文件与") + "会话历史附件…");
        }
        result = await relay("ATTACH_FILE", {
          filename: data.filename, mimeType: data.mime_type, content: data.content,
          files: finalFiles, promptText: data.attachment_prompt,
        }, job.target).catch(error => ({ ok: false, reason: error.message }));
      }
      if (!current()) return;
      if (!result.ok || !result.attached) {
        transcriptFallback = {
          data, target: job.target,
          chunks: splitTranscriptChunks(data.content, { lang: job.lang, protocol: data.collaboration_protocol }),
        };
        render();
      }
      const wsSummary = wsFiles.length
        ? ("（含 " + wsFiles.length + " 个独立工作区文件" + (batches.length > 1 ? "，已分 " + batches.length + " 批上传" : "") + "）")
        : "";
      const message = (result.ok && result.attached
        ? "Markdown 历史与工作区附件已挂载" + wsSummary + "。请检查附件和提示词后手动发送。"
        : "附件挂载未获确认。请下载后拖入 Gemini，或选择多轮分段发送。") + exportNote(data);
      if (result.filled) show(message);
      else await fillOrCopy(data.attachment_prompt, job.target, current, message);
    }, target);
  }

  async function downloadTranscript() {
    return withHandoff(async (job, current) => {
      const data = transcriptFallback?.data || await sessionExport(job, "transcript");
      if (!current()) return;
      const url = URL.createObjectURL(new Blob([data.content], { type: data.mime_type }));
      const link = document.createElement("a");
      link.href = url;
      link.download = data.filename;
      document.body.append(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      job.target = transcriptFallback?.target || targetOf(await refreshPage());
      await fillOrCopy(data.attachment_prompt, job.target, current,
        "已请求下载 Markdown。请将文件拖入 Gemini，检查后手动发送。" + exportNote(data));
    });
  }

  async function transcriptPageStatus(job) {
    let timer;
    try {
      const status = await Promise.race([
        relay("GET_PAGE_STATUS", {}, { tabId: job.target.tabId }),
        new Promise((_, reject) => {
          timer = setTimeout(() => reject(new Error("等待 Gemini 页面状态超时。")), 5000);
        }),
      ]);
      const liveTarget = targetOf(status);
      if (status.ok && isNewChatTransition(job.target, liveTarget)) {
        job.target = liveTarget;
      }
      if (!status.ok || !sameTarget(liveTarget, job.target) || !status.hasInput) {
        throw new Error(status.reason || "Gemini 对话已更改或输入框不可用。");
      }
      return status;
    } finally {
      clearTimeout(timer);
    }
  }

  async function waitForTranscriptReply(job, current, previousCount) {
    const deadline = performance.now() + REPLY_TIMEOUT_MS;
    let generating = false;
    while (current() && performance.now() < deadline) {
      const status = await transcriptPageStatus(job);
      if (!current()) return;
      if (status.generating) generating = true;
      else if (generating || (status.responseCount > previousCount && status.responseSettled)) return;
      await new Promise(resolve => setTimeout(resolve, 350));
    }
    if (current()) throw new Error("等待 Gemini 回复超时。请检查最后已发送的分段和当前草稿。");
  }

  async function sendTranscriptChunks() {
    const fallback = transcriptFallback;
    if (!fallback || switchingSession || busy || run) return;
    if (mode === "full") pause("");
    return withHandoff(async (job, current) => {
      job.target ||= targetOf(await refreshPage());
      if (!current()) return;
      if (!job.target) throw new Error("未找到 Gemini 标签页。");
      const { chunks, data } = fallback;
      for (const [index, chunk] of chunks.entries()) {
        const status = await transcriptPageStatus(job);
        if (!current()) return;
        if (status.generating) throw new Error("Gemini 正在回复，请等待结束。");
        if (status.hasAttachments) throw new Error("Gemini 草稿中已有附件。请先移除附件再使用分段发送。");
        const autoSend = index < chunks.length - 1;
        show("正在填入第 " + (index + 1) + "/" + chunks.length + " 段…");
        const result = await fill(chunk, autoSend, job.target, false);
        if (!current()) return;
        if (!autoSend) break;
        // The content script confirms new-chat navigation only for this exact send.
        const previousCount = result.pageKey === job.target.pageKey || !result.pageKey ? status.responseCount : 0;
        if (result.pageKey) {
          job.target = { ...job.target, pageKey: result.pageKey };
          fallback.target = job.target;
        }
        await waitForTranscriptReply(job, current, previousCount);
        if (!current()) return;
      }
      show("最后一段已填入 Gemini。请检查后手动发送。" + exportNote(data));
    }, fallback.target);
  }

  async function selectBinding(path, body, inject, onSelected) {
    if (switchingSession || handoffRun || busy || run || transport !== "connected") return;
    const version = connectionVersion;
    const previousBinding = info.binding_id;
    switchingSession = true;
    render();
    try {
      const target = inject ? targetOf(await refreshPage()) : null;
      if (version !== connectionVersion || previousBinding !== info.binding_id || transport !== "connected") return;
      const result = await api(path, "POST", body);
      if (version !== connectionVersion ||
          (info.binding_id !== previousBinding && info.binding_id !== result.info.binding_id)) return;
      if (info.binding_id !== result.info.binding_id) applyBinding(result.info);
      const current = () => version === connectionVersion && info.binding_id === result.info.binding_id &&
        transport === "connected";
      await onSelected(target, current);
    } finally {
      if (version === connectionVersion) {
        switchingSession = false;
        render();
      }
    }
  }

  async function selectSession(id, inject) {
    return selectBinding("/api/sessions/select", { session_id: id }, inject, async target => {
      show("已绑定 Codex 会话。");
      void refreshSessions();
      if (inject) await injectHandoff(target);
    });
  }

  async function pickWorkspace() {
    if (switchingSession || handoffRun || busy || run || transport !== "connected" || info.cwd_locked) return;
    const version = connectionVersion;
    const initial = byId("new-workspace-path").value.trim() || info.cwd || info.default_cwd || "";
    switchingSession = true;
    show("正在打开系统文件夹选择窗口…");
    render();
    try {
      const result = await api("/api/workspace/pick", "POST", initial ? { initial_dir: initial } : {}, 120000);
      if (version !== connectionVersion) return;
      if (result.cancelled || !result.cwd) {
        show("已取消选择文件夹。");
        return;
      }
      byId("new-workspace-path").value = result.cwd;
      show("已选择目录：" + result.cwd + "。点击「新建会话并注入开场提示词」或「仅开新会话」即可启用。");
    } finally {
      if (version === connectionVersion) {
        switchingSession = false;
        render();
      }
    }
  }

  async function selectBackend(next) {
    if (next !== "codex" && next !== "dsh") return;
    if (next === activeBackend()) return;
    return selectBinding("/api/backend/select", { backend: next }, false, async () => {
      if (!info.cwd_locked) byId("new-workspace-path").value = info.cwd || info.default_cwd || "";
      show("已切换本地执行后端为 " + backendLabel(next) + "。");
      void refreshWorkspaces();
      if (byId("sessions-picker").open) void refreshSessions();
    });
  }

  async function selectWorkspace(inject) {
    const cwd = byId("new-workspace-path").value.trim();
    const payload = cwd ? { cwd } : {};
    const lang = handoffLanguage();
    return selectBinding("/api/workspace/select", payload, inject, async (target, current) => {
      byId("new-workspace-path").value = info.cwd;
      if (inject) {
        const prompt = typeof bootstrapPrompt === "function" ? bootstrapPrompt(lang, activeBackend()) : BOOTSTRAP_PROMPTS[lang];
        await fillOrCopy(
          prompt, target, current,
          "已新建 " + backendLabel() + " 空白会话，开场提示词已自动发送给 Gemini。",
          { autoSend: true, requireEmpty: true },
        );
      } else {
        show("已新建 " + backendLabel() + " 空白会话（" + info.cwd + "）。");
      }
    });
  }

  function renderHistory() {
    const list = byId("history");
    const expanded = new Set([...list.querySelectorAll("details[open]")].map(item => item.dataset.id));
    list.replaceChildren();
    const tasks = [...history.values()].sort((a, b) => (b.finished_at || "").localeCompare(a.finished_at || ""));
    if (!tasks.length) {
      const empty = document.createElement("p");
      empty.className = "muted";
      empty.textContent = "No completed tasks.";
      list.append(empty);
    }
    for (const task of tasks) {
      const details = document.createElement("details");
      details.dataset.id = task.task_id;
      details.open = expanded.has(task.task_id);
      const summary = document.createElement("summary");
      const text = (task.prompt || "Codex task").replace(/\s+/g, " ").trim();
      summary.textContent = String(task.status || "unknown").toUpperCase() + " · " + text.slice(0, 72) + (text.length > 72 ? "…" : "");
      const meta = document.createElement("div");
      meta.className = "history-meta";
      meta.textContent = (task.finished_at ? new Date(task.finished_at).toLocaleString() : "") +
        (task.duration == null ? "" : " · " + Number(task.duration).toFixed(1) + "s");
      const prompt = document.createElement("p");
      prompt.className = "history-summary";
      prompt.textContent = task.prompt || "";
      const receipt = document.createElement("pre");
      receipt.textContent = task.receipt || "Receipt unavailable.";
      receipt.tabIndex = 0;
      const activity = document.createElement("pre");
      activity.hidden = true;
      activity.tabIndex = 0;
      let loaded = false;
      details.addEventListener("toggle", safe(async () => {
        if (!details.open || loaded || transport !== "connected") return;
        loaded = true;
        try {
          const detail = await api("/api/tasks/" + encodeURIComponent(task.task_id));
          prompt.textContent = detail.prompt || "";
          activity.textContent = (detail.logs || []).map(event => event.message || event.type || "").filter(Boolean).join("\n");
          activity.hidden = !activity.textContent;
        } catch (error) {
          loaded = false;
          if (details.isConnected) throw error;
        }
      }));
      const actions = document.createElement("div");
      actions.className = "actions";
      for (const [label, handler] of [
        ["Fill into Gemini", () => useReceipt(task, false)], ["Copy", () => copy(task.receipt)],
      ]) {
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = label;
        button.disabled = !task.receipt;
        button.addEventListener("click", safe(handler));
        actions.append(button);
      }
      details.append(summary, meta, prompt, receipt, activity, actions);
      list.append(details);
    }
  }

  async function copy(text) {
    await navigator.clipboard.writeText(text);
    show("Copied to clipboard.");
  }

  async function useReceipt(task, send) {
    if (!task?.receipt) return;
    const target = targetOf(task.source) || targetOf(await refreshPage());
    const artRes = await attachTaskArtifacts(task, target);
    const sendTarget = artRes.target || target;
    const sendTiming = (send && artRes.attached) ? { sendReadyTimeoutMs: 20000, sendConfirmMs: 20000 } : {};
    await fill(task.receipt, send, sendTarget, false, sendTiming);
    show(send
      ? (artRes.attached ? "Receipt and " + artRes.fileCount + " artifact file(s) sent to Gemini." : "Receipt sent to Gemini.")
      : (artRes.attached ? "Receipt and " + artRes.fileCount + " artifact file(s) filled in Gemini." : "Receipt filled in Gemini."));
  }

  function collapseDiff() {
    byId("diff-panel").hidden = true;
    byId("view-diff").setAttribute("aria-expanded", "false");
    byId("diff").textContent = "";
  }

  async function viewDiff() {
    if (!byId("diff-panel").hidden) {
      collapseDiff();
      render();
      return;
    }
    const data = await api("/api/git/diff");
    const sections = [data.branch && "Branch " + data.branch, data.status_short, data.diff_stat, data.diff];
    byId("diff").textContent = sections.filter(Boolean).join("\n\n") ||
      (data.is_git_repo ? "Working tree is clean." : "The workspace is outside a Git worktree.");
    byId("diff-panel").hidden = false;
    byId("view-diff").setAttribute("aria-expanded", "true");
  }

  async function scanPage() {
    const result = await relay("SCAN_LATEST");
    if (!result.ok) throw new Error(result.reason);
    for (const candidate of result.tasks) {
      stage({ ...candidate, tabId: result.tabId, pageKey: result.pageKey, autoEpoch: null });
    }
    show(result.tasks.length ? "Found " + result.tasks.length + " task block(s) for manual review." : "No task blocks in the latest reply.");
  }

  async function diagnose() {
    const result = await relay("RUN_DOM_DIAGNOSTICS");
    if (!result.ok) throw new Error(result.reason);
    const report = byId("diagnostics");
    report.replaceChildren();
    for (const [category, selectors] of Object.entries(result.selectors)) {
      const details = document.createElement("details");
      const heading = document.createElement("summary");
      const hits = selectors.filter(item => item.count).length;
      heading.className = hits ? "hit" : "miss";
      heading.textContent = category + " · " + hits + " / " + selectors.length + " matched";
      details.append(heading);
      for (const item of selectors) {
        const line = document.createElement("div");
        line.className = item.count ? "hit" : "miss";
        const selector = document.createElement("code");
        selector.textContent = item.selector;
        line.append(selector, " — " + (item.error ? "Invalid selector" : item.count + " found, " + item.visible + " visible"));
        details.append(line);
      }
      report.append(details);
    }
  }

  async function saveSelectors(reset = false) {
    const value = reset ? {} : JSON.parse(byId("selector-editor").value);
    const response = await fetch(chrome.runtime.getURL("selectors.json"));
    const defaults = await response.json();
    if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error("Use a JSON object of selector arrays.");
    for (const [key, items] of Object.entries(value)) {
      if (!Object.hasOwn(defaults, key) || !Array.isArray(items)) throw new Error("Invalid selector category: " + key);
      for (const selector of items) {
        if (typeof selector !== "string" || !selector.trim()) throw new Error("Use nonempty CSS selectors in " + key + ".");
        try {
          document.querySelector(selector);
        } catch {
          throw new Error("Invalid CSS selector in " + key + ": " + selector);
        }
      }
    }
    await chrome.storage.local.set({ customSelectors: value });
    await relay("UPDATE_SELECTORS");
    byId("selector-editor").value = JSON.stringify(value, null, 2);
    show(reset ? "Default selectors restored." : "Selector overrides saved.");
  }

  function onPageEvent({ event, data, tabId }) {
    if (!data?.pageKey) return;
    const target = { tabId, pageKey: data.pageKey };
    if (event === "PAGE_READY") {
      if (run?.target?.tabId === tabId && run.target.pageKey !== data.pageKey &&
          data.continued && data.previousPageKey === run.target.pageKey) {
        run.target = target;
      }
      if (mode === "full" && autoTarget?.tabId === tabId && autoTarget.pageKey !== data.pageKey) {
        if (data.continued && data.previousPageKey === autoTarget.pageKey) autoTarget = target;
        else if (automating) pause("The Gemini conversation changed. Resume Full-Auto to bind the new conversation.", "error");
      }
      void refreshPage();
      return;
    }
    if (event === "GEMINI_DONE_SIGNAL") {
      if (mode === "full" && automating && sameTarget(target, autoTarget) && data.detectedAt >= armedSince) {
        pause("Gemini signaled [GCB:DONE]. Full-Auto stopped.");
      }
      return;
    }
    const manual = event === "CODEX_BLOCK_CLICK";
    if (!manual && page?.tabId !== tabId && !sameTarget(target, autoTarget)) return;
    const fresh = event === "NEW_CODEX_TASK" && !data.preexisting && mode === "full" && automating &&
      sameTarget(target, autoTarget) && data.detectedAt >= armedSince;
    const candidate = { ...data, ...target, autoEpoch: fresh ? autoEpoch : null };
    if (manual) {
      preview(candidate);
    } else {
      stage(candidate);
      if (event === "NEW_CODEX_TASK" && !data.preexisting && candidate.options?.read_files && mode === "semi") {
        void submit(candidate.prompt, candidate.options, candidate);
      } else {
        void dispatchNext();
      }
    }
  }

  function safe(handler) {
    return event => Promise.resolve().then(() => handler(event)).catch(error => show(error.message, "error"));
  }

  function listen(id, handler) {
    byId(id).addEventListener("click", safe(handler));
  }

  function switchTab(active) {
    for (const tab of document.querySelectorAll("[role='tab']")) {
      tab.setAttribute("aria-selected", String(tab === active));
      tab.tabIndex = tab === active ? 0 : -1;
      byId(tab.getAttribute("aria-controls")).hidden = tab !== active;
    }
    if (active.id === "history-tab") {
      renderHistory();
      void refreshHistory();
    }
  }

  async function init() {
    const currentWindow = await chrome.windows.getCurrent().catch(() => null);
    windowId = currentWindow?.id;
    const saved = await chrome.storage.local.get(["bridgeConnection", "automationSettings", "customSelectors"]);
    const stored = saved.bridgeConnection;
    if (stored?.url && typeof stored.token === "string") {
      try {
        settings = { url: normalizeURL(stored.url), token: stored.token, reconnect: Boolean(stored.reconnect && stored.token) };
      } catch {
        show("Enter a valid loopback Bridge URL.", "error");
      }
    }
    maxTurns = Math.max(1, Math.min(20, parseInt(saved.automationSettings?.maxTurns, 10) || 5));
    pauseOnFailure = saved.automationSettings?.pauseOnFailure !== false;
    byId("max-turns").value = maxTurns;
    byId("pause-on-failure").checked = pauseOnFailure;
    byId("bridge-url").value = settings.url;
    byId("pairing-token").value = settings.token;
    byId("selector-editor").value = JSON.stringify(saved.customSelectors || {}, null, 2);
    chrome.runtime.onMessage.addListener(message => {
      if (windowId !== undefined && message?.windowId !== windowId) return;
      if (message?.type === "GCB_PAGE_EVENT") onPageEvent(message);
      if (message?.type === "GCB_ACTIVE_PAGE_CHANGED") void refreshPage();
    });
    await refreshPage();
    listenersReady = true;
    lastBadge = undefined;
    render();
    if (settings.reconnect) void connect(connectionVersion);
  }

  byId("connection-form").addEventListener("submit", event => {
    event.preventDefault();
    void safe(saveConnection)(event);
  });
  listen("disconnect", disconnect);
  listen("switch-session", () => openSessions(true));
  listen("inject-handoff", () => injectHandoff());
  if (byId("open-handoff-dir-modal")) {
    listen("open-handoff-dir-modal", () => {
      showHandoffDirConfirm({
        manualOpen: true,
        target: null,
        detectedDir: byId("handoff-files-dir")?.value.trim() || info.cwd || "",
        sessionCwd: info.cwd || "",
        fileCount: 0,
        batchCount: 0,
      });
    });
  }
  if (byId("pick-handoff-dir")) {
    listen("pick-handoff-dir", async () => {
      if (transport !== "connected" || busy || run || switchingSession || handoffRun) return;
      const initial = byId("handoff-files-dir")?.value.trim() || info.cwd || "";
      const result = await api("/api/workspace/pick", "POST", initial ? { initial_dir: initial } : {});
      if (result.cancelled || !result.path) return;
      byId("handoff-files-dir").value = result.path;
      updateHandoffDirBadge();
      show("已选择附件目录：" + result.path);
    });
  }
  if (byId("handoff-confirm-detected")) {
    listen("handoff-confirm-detected", async () => {
      const pending = pendingHandoffConfirm;
      const chosen = byId("handoff-files-dir")?.value.trim() || pending?.detectedDir || "";
      updateHandoffDirBadge();
      hideHandoffDirConfirm();
      if (pending?.manualOpen) {
        show(chosen ? ("已设置附件目录：" + chosen) : "已恢复默认自动识别附件目录。");
        return;
      }
      if (pending) await injectHandoff(pending.target, chosen);
    });
  }
  if (byId("handoff-confirm-cwd")) {
    listen("handoff-confirm-cwd", async () => {
      const pending = pendingHandoffConfirm;
      const cwd = pending?.sessionCwd || info.cwd || "";
      if (byId("handoff-files-dir")) byId("handoff-files-dir").value = cwd;
      updateHandoffDirBadge();
      hideHandoffDirConfirm();
      if (pending && !pending.manualOpen) await injectHandoff(pending.target, cwd);
      else show("已切回原工作区：" + cwd);
    });
  }
  if (byId("handoff-confirm-none")) {
    listen("handoff-confirm-none", async () => {
      const pending = pendingHandoffConfirm;
      hideHandoffDirConfirm();
      if (pending && !pending.manualOpen) await injectHandoff(pending.target, "__none__");
      else {
        if (byId("handoff-files-dir")) byId("handoff-files-dir").value = "__none__";
        updateHandoffDirBadge();
        show("已设为仅传历史 .md。");
      }
    });
  }
  if (byId("handoff-confirm-cancel")) {
    listen("handoff-confirm-cancel", () => {
      hideHandoffDirConfirm();
      show("已取消。");
    });
  }
  listen("download-transcript", downloadTranscript);
  listen("send-transcript-chunks", sendTranscriptChunks);
  byId("handoff-lang").addEventListener("change", () => {
    transcriptFallback = null;
    render();
  });
  byId("new-workspace-path").addEventListener("input", render);
  byId("new-workspace-form").addEventListener("submit", event => {
    event.preventDefault();
    void safe(() => selectWorkspace(true))();
  });
  listen("new-session-bind", () => selectWorkspace(false));
  listen("pick-workspace", pickWorkspace);
  byId("sessions-picker").addEventListener("toggle", () => {
    if (byId("sessions-picker").open) void refreshSessions();
  });
  byId("sessions-form").addEventListener("submit", event => {
    event.preventDefault();
    clearTimeout(sessionSearchTimer);
    void refreshSessions();
  });
  byId("sessions-query").addEventListener("input", () => {
    clearTimeout(sessionSearchTimer);
    sessionSearchTimer = setTimeout(refreshSessions, 250);
  });
  for (const filter of ["sessions-archived", "sessions-subagents"]) {
    byId(filter).addEventListener("change", refreshSessions);
  }
  listen("reset-thread", async () => {
    const result = await api("/api/thread/reset", "POST");
    info.thread_id = result.thread_id;
    info.active_session = null;
    transcriptFallback = null;
    show("Codex thread reset.");
    render();
  });
  listen("run", () => runComposer());
  listen("skip", skip);
  listen("stop", stop);
  listen("resume-auto", arm);
  listen("reset-counter", () => {
    turns = 0;
    show("Turn counter reset.");
    render();
  });
  listen("fill-receipt", () => useReceipt(lastReceipt, false));
  listen("send-receipt", () => useReceipt(lastReceipt, true));
  listen("copy-receipt", () => copy(lastReceipt.receipt));
  listen("view-diff", viewDiff);
  listen("scan", scanPage);
  listen("diagnose", diagnose);
  listen("save-selectors", () => saveSelectors());
  listen("reset-selectors", () => saveSelectors(true));
  for (const language of ["zh", "en"]) {
    const currentPrompt = () => typeof bootstrapPrompt === "function" ? bootstrapPrompt(language, activeBackend()) : BOOTSTRAP_PROMPTS[language];
    listen(language + "-fill", async () => {
      await fill(currentPrompt(), false);
      show("Bootstrap prompt filled. Review it and send it in Gemini.");
    });
    listen(language + "-copy", () => copy(currentPrompt()));
  }
  for (const radio of document.querySelectorAll("input[name='backend']")) {
    radio.addEventListener("change", safe(() => selectBackend(radio.value)));
  }
  for (const radio of document.querySelectorAll("input[name='mode']")) {
    radio.addEventListener("change", () => changeMode(radio.value));
  }
  for (const id of ["max-turns", "pause-on-failure"]) {
    byId(id).addEventListener("change", safe(async () => {
      maxTurns = Math.max(1, Math.min(20, parseInt(byId("max-turns").value, 10) || 5));
      byId("max-turns").value = maxTurns;
      pauseOnFailure = byId("pause-on-failure").checked;
      await chrome.storage.local.set({ automationSettings: { maxTurns, pauseOnFailure } });
      if (mode === "full" && automating && turns >= maxTurns) pause("Full-Auto stopped at the turn limit.");
      render();
    }));
  }
  for (const tab of document.querySelectorAll("[role='tab']")) {
    tab.addEventListener("click", () => switchTab(tab));
    tab.addEventListener("keydown", event => {
      const tabs = [...document.querySelectorAll("[role='tab']")];
      const index = tabs.indexOf(tab);
      const next = {
        ArrowLeft: tabs[(index + tabs.length - 1) % tabs.length],
        ArrowRight: tabs[(index + 1) % tabs.length], Home: tabs[0], End: tabs.at(-1),
      }[event.key];
      if (next) {
        event.preventDefault();
        switchTab(next);
        next.focus();
      }
    });
  }
  function editComposer() {
    if (selection) selection.autoEpoch = null;
    render();
  }
  byId("prompt").addEventListener("input", editComposer);
  byId("new-thread").addEventListener("change", editComposer);
  byId("sandbox").addEventListener("change", editComposer);
  setInterval(() => {
    lastBadge = undefined;
    render();
  }, 20000);
  render();
  void init().catch(error => show(error.message, "error"));
})();
