(() => {
  "use strict";

  const { parseCodexBlock, hashTask, detectDoneSignal } = globalThis.GCBProtocol;
  const STABLE_MS = 1200;
  const SEND_CONFIRM_MS = 2000;
  const TEXT_BLOCKS = new Set(["BLOCKQUOTE", "CODE-BLOCK", "DIV", "H1", "H2", "H3", "H4", "H5", "H6", "LI", "P", "PRE"]);
  const instance = crypto.randomUUID();
  const sleep = milliseconds => new Promise(resolve => setTimeout(resolve, milliseconds));
  const pageKey = () => instance + location.pathname;
  const blocks = new WeakMap();
  const blockStates = new Map();
  const seenHashes = new Set();
  let preexisting = new WeakSet();
  let defaultSelectors;
  let selectors;
  let currentPage = pageKey();
  let baselineUntil = Infinity;
  let latestNode = null;
  let latestText = "";
  let stableSince = 0;
  let lastBusy = false;
  let armed = false;
  let announced = false;
  let pendingSend = null;
  let fillEpoch = 0;
  let scheduled = 0;
  let settleTimer = 0;

  function notify(event, data = {}) {
    chrome.runtime.sendMessage({ type: "GCB_FROM_PAGE", event, data: { ...data, pageKey: pageKey() } }).catch(() => {});
  }

  async function loadSelectors() {
    if (!defaultSelectors) {
      const response = await fetch(chrome.runtime.getURL("selectors.json"));
      if (!response.ok) throw new Error("Could not load selectors.json.");
      defaultSelectors = await response.json();
    }
    const { customSelectors } = await chrome.storage.local.get("customSelectors");
    selectors = {};
    for (const [key, defaults] of Object.entries(defaultSelectors)) {
      const custom = customSelectors?.[key];
      const additions = Array.isArray(custom) ? custom.filter(value => typeof value === "string" && value.trim()) : [];
      selectors[key] = [...new Set([...additions, ...defaults])];
    }
  }

  function matches(scope, selector, includeSelf = false) {
    try {
      return [...(includeSelf && scope.matches?.(selector) ? [scope] : []), ...scope.querySelectorAll(selector)];
    } catch {
      return []; // Invalid custom selectors are reported in diagnostics.
    }
  }

  function first(key, scope = document, accept = () => true, includeSelf = false) {
    for (const selector of selectors[key]) {
      const node = matches(scope, selector, includeSelf).find(accept);
      if (node) return node;
    }
    return null;
  }

  function outerMatches(key, scope = document, accept = () => true) {
    const nodes = new Set(selectors[key].flatMap(selector => matches(scope, selector)).filter(accept));
    return [...nodes].filter(node => {
      for (let parent = node.parentElement; parent && parent !== scope; parent = parent.parentElement) {
        if (nodes.has(parent)) return false;
      }
      return true;
    }).sort((a, b) => a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1);
  }

  function visible(node) {
    if (!node?.getClientRects().length || node.closest("[hidden], [inert]")) return false;
    if (node.checkVisibility && !node.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })) return false;
    const style = getComputedStyle(node);
    return style.visibility === "visible" && style.opacity !== "0";
  }

  function busy() {
    return Boolean(first("stopButton", document, visible) || first("streamingIndicator", document, visible));
  }

  function responses() {
    return outerMatches("modelResponses", document, visible);
  }

  function language(block, code) {
    const candidates = [block, code];
    for (const selector of selectors.codeBlockLang) candidates.push(...matches(block, selector, true));
    let fallback = "";
    for (const node of candidates) {
      if (!node) continue;
      const hint = node.getAttribute("data-language") || node.getAttribute("lang") ||
        [...node.classList].map(name => name.match(/^(?:language|lang)-(.+)$/i)?.[1]).find(Boolean) ||
        (node !== block && node !== code ? node.textContent.trim() : "");
      if (/^(codex|codex-task|dsh|dsh-task|deepseek|deepseek-harness)$/i.test(hint.trim())) return hint;
      if (hint && !fallback) fallback = hint;
    }
    return fallback;
  }

  function taskBlocks(response, includeHidden = false) {
    if (!response) return [];
    const results = [];
    for (const block of outerMatches("codeBlocks", response, includeHidden ? () => true : visible)) {
      const code = first("codeBlockText", block, () => true, true) || block;
      const task = parseCodexBlock(code.textContent, language(block, code));
      if (task) results.push({ block, ...task, hash: hashTask(task.prompt, task.options) });
    }
    return results;
  }

  const labels = {
    preexisting: "History", ready: "Ready", queued: "Queued", running: "Running",
    ok: "Done", failed: "Failed", timeout: "Timed out", cancelled: "Cancelled", skipped: "Skipped",
    interrupted: "Interrupted",
  };

  function paintBlock(entry, state) {
    entry.bar.dataset.state = state;
    entry.label.textContent = labels[state] || state;
    entry.button.disabled = state === "running" || state === "queued";
  }

  function attachBlock(candidate, historical) {
    const { block, prompt, options, hash } = candidate;
    let entry = blocks.get(block);
    if (entry?.data.hash === hash) {
      if (!entry.bar.isConnected) block.after(entry.bar);
      return entry;
    }
    entry?.bar.remove();
    const bar = document.createElement("div");
    bar.dataset.gcbUi = "task";
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = "▶ Send to Bridge";
    const label = document.createElement("span");
    bar.append(button, label);
    const data = { prompt, options, hash, blockId: crypto.randomUUID(), preexisting: historical };
    entry = { bar, button, label, data };
    button.addEventListener("click", event => {
      if (!event.isTrusted) return;
      notify("CODEX_BLOCK_CLICK", data);
    });
    block.after(bar);
    blocks.set(block, entry);
    paintBlock(entry, blockStates.get(hash) || (historical ? "preexisting" : "ready"));
    return entry;
  }

  function markHistory(nodes) {
    for (const response of nodes) {
      preexisting.add(response);
      for (const candidate of taskBlocks(response, true)) {
        seenHashes.add(candidate.hash);
        attachBlock(candidate, true);
      }
    }
  }

  function readResponseText(node) {
    if (!node) return "";
    const parts = [];
    function visit(child) {
      if (child.nodeType === Node.TEXT_NODE) {
        parts.push(child.textContent);
        return;
      }
      if (child.nodeType !== Node.ELEMENT_NODE ||
          child.matches("[data-gcb-ui], [hidden], [aria-hidden='true'], button, [role='button'], script, style")) return;
      if (child.tagName === "BR") parts.push("\n");
      const block = TEXT_BLOCKS.has(child.tagName);
      if (block) parts.push("\n");
      for (const nested of child.childNodes) visit(nested);
      if (block) parts.push("\n");
    }
    visit(node);
    return parts.join("");
  }

  function normalizedText(text) {
    return text.replace(/\s+/g, " ").trim();
  }

  function matchingUserMessages(text) {
    const snippet = text.slice(0, 64);
    return outerMatches("userMessages", document, visible).map(node => {
      // The message container can also have a toolbar, avatar or timestamp.
      const message = node.querySelector(".query-text, [data-message-text]") || node;
      const actual = normalizedText(readResponseText(message));
      if (!actual) return false;
      return actual === text || (snippet.length >= 16 && actual.includes(snippet));
    });
  }

  function isNewChatPath(key) {
    if (!key || !key.startsWith(instance)) return false;
    return /^(?:\/u\/\d+)?\/app\/?$/.test(key.slice(instance.length));
  }

  function forwardedToNewChat(attempt) {
    const editor = inputBox();
    if (!attempt || !isNewChatPath(attempt.from) || pageKey() === attempt.from ||
        performance.now() > attempt.expires || !editor || textIn(editor).trim()) return false;
    const matches = matchingUserMessages(attempt.text);
    return matches.at(-1) === true && matches.filter(Boolean).length > attempt.previousMatches;
  }

  function scan() {
    clearTimeout(settleTimer);
    if (!selectors) return;
    const now = performance.now();
    const nextPage = pageKey();
    if (nextPage !== currentPage) {
      const previousPageKey = currentPage;
      const attempt = pendingSend?.from === previousPageKey ? pendingSend : null;
      const continued = Boolean(forwardedToNewChat(attempt));
      if (attempt && previousPageKey === instance + "/app" && !continued && now < attempt.expires) {
        waitForScan(attempt.expires - now);
        return;
      }
      currentPage = nextPage;
      latestNode = null;
      lastBusy = false;
      preexisting = new WeakSet();
      blockStates.clear();
      seenHashes.clear();
      baselineUntil = continued ? now : now + STABLE_MS;
      armed = continued;
      if (!continued) markHistory(outerMatches("modelResponses"));
      notify("PAGE_READY", { previousPageKey, continued });
    }

    const nodes = responses();
    const generating = busy();
    if (now < baselineUntil && !armed) {
      markHistory(outerMatches("modelResponses"));
    }
    const latest = nodes.at(-1) || null;
    if (latest && now >= baselineUntil && !preexisting.has(latest)) {
      armed = true;
    }
    const text = readResponseText(latest);
    if (latest !== latestNode || text !== latestText) {
      latestText = text;
      latestNode = latest;
      stableSince = now;
      announced = false;
    }
    if (generating) {
      if (!lastBusy && now >= baselineUntil) armed = true;
      stableSince = now;
    } else if (lastBusy) {
      stableSince = now;
    }
    lastBusy = generating;
    if (!latest || generating) return;
    const remaining = STABLE_MS - (now - stableSince);
    if (remaining > 0) {
      waitForScan(remaining);
      return;
    }

    const candidates = taskBlocks(latest);
    const historical = preexisting.has(latest) || !armed;
    for (const candidate of candidates) {
      const seen = seenHashes.has(candidate.hash);
      const entry = attachBlock(candidate, historical || seen);
      if (!historical && !seen) {
        notify("NEW_CODEX_TASK", { ...entry.data, detectedAt: performance.timeOrigin + performance.now() });
      }
      seenHashes.add(candidate.hash);
    }
    if (!announced && !historical && !candidates.length && detectDoneSignal(text)) {
      notify("GEMINI_DONE_SIGNAL", { detectedAt: performance.timeOrigin + performance.now() });
    }
    if (!announced && !historical) {
      announced = true;
      preexisting.add(latest);
      armed = false;
    }
  }

  function waitForScan(milliseconds) {
    clearTimeout(settleTimer);
    settleTimer = setTimeout(scan, Math.ceil(milliseconds));
  }

  function scheduleScan() {
    clearTimeout(settleTimer);
    if (!scheduled) {
      scheduled = setTimeout(() => {
        scheduled = 0;
        scan();
      }, 120);
    }
  }

  function noteSend(text, confirmMs = SEND_CONFIRM_MS) {
    const message = normalizedText(text || "");
    if (!message) return null;
    pendingSend = {
      from: pageKey(), text: message, previousMatches: matchingUserMessages(message).filter(Boolean).length,
      expires: performance.now() + Math.max(SEND_CONFIRM_MS, Number(confirmMs) || SEND_CONFIRM_MS),
    };
    if (latestNode) preexisting.add(latestNode);
    armed = true;
    return pendingSend;
  }

  function inputBox() {
    return first("inputBox", document, visible);
  }

  function availableButton(node) {
    return visible(node) && !node.matches(":disabled, [aria-disabled='true'], [disabled]");
  }

  function textIn(input) {
    if (!input) return "";
    return input.tagName === "TEXTAREA" ? input.value : input.innerText;
  }

  function attachmentArea(input) {
    return input.closest("input-area-v2, .input-area-container, form") ||
      input.closest("rich-textarea")?.parentElement || input;
  }

  function attachmentCount(input) {
    return outerMatches("attachmentChip", attachmentArea(input), visible).length;
  }

  function hasAttachmentName(input, filename) {
    const hay = (textIn(input) || "") + "\n" + (attachmentArea(input).innerText || "");
    if (!hay.trim() || !filename) return false;
    if (hay.includes(filename)) return true;
    const prefix = filename.length >= 12 ? filename.slice(0, 12) : "";
    return Boolean(prefix && hay.includes(prefix));
  }

  async function attachFile({ files, filename, mimeType, content, promptText, autoSend = false, expectedPageKey }) {
    const startPage = pageKey();
    if (expectedPageKey && expectedPageKey !== startPage) {
      return { ok: false, reason: "The Gemini conversation changed.", pageKey: startPage };
    }
    const input = inputBox();
    if (!input) return { ok: false, reason: "Gemini input box not found.", pageKey: startPage };
    const rawList = Array.isArray(files) && files.length
      ? files
      : [{ filename, mimeType, content }];
    const fileList = rawList.filter(item =>
      item && typeof item.content === "string" && typeof item.filename === "string" && item.filename.trim()
    );
    if (!fileList.length) {
      return { ok: false, reason: "A filename and text content are required.", pageKey: startPage };
    }

    const operation = ++fillEpoch;
    const current = () => operation === fillEpoch && pageKey() === startPage;
    const result = {
      ok: true, attached: false, attachedCount: 0, method: null, filled: false, sent: false,
      fillReason: null, pageKey: startPage,
    };
    const baseline = attachmentCount(input);
    const hadNames = new Set(fileList.map(f => f.filename).filter(name => hasAttachmentName(input, name)));
    const attempts = {
      fileInput(editor, transfer) {
        const control = first("fileInput", attachmentArea(editor)) || first("fileInput");
        if (!control) return false;
        control.files = transfer.files;
        control.dispatchEvent(new Event("input", { bubbles: true, composed: true }));
        control.dispatchEvent(new Event("change", { bubbles: true, composed: true }));
        return true;
      },
      paste(editor, transfer) {
        editor.dispatchEvent(new ClipboardEvent("paste", {
          bubbles: true, cancelable: true, composed: true, clipboardData: transfer,
        }));
        return true;
      },
      drop(editor, transfer) {
        const container = editor.closest("rich-textarea, .input-area-container, form") || editor;
        for (const type of ["dragenter", "dragover", "drop"]) {
          container.dispatchEvent(new DragEvent(type, {
            bubbles: true, cancelable: true, composed: true, dataTransfer: transfer,
          }));
        }
        return true;
      },
    };
    const maxPolls = fileList.length > 1 ? 14 : 6;
    for (const [method, attempt] of Object.entries(attempts)) {
      if (!current()) break;
      const editor = inputBox();
      if (!editor) break;
      try {
        const transfer = new DataTransfer();
        for (const item of fileList) {
          transfer.items.add(new File([item.content], item.filename, { type: item.mimeType || "text/markdown" }));
        }
        if (!attempt(editor, transfer)) continue;
      } catch {
        continue; // Some Gemini variants reject synthetic file events.
      }
      for (let poll = 0; poll < maxPolls && current(); poll += 1) {
        await sleep(120);
        if (!current()) break;
        const liveInput = inputBox();
        if (!liveInput) continue;
        const delta = attachmentCount(liveInput) - baseline;
        const nameSeen = fileList.some(f => !hadNames.has(f.filename) && hasAttachmentName(liveInput, f.filename));
        if (delta >= fileList.length || (fileList.length === 1 && (delta > 0 || nameSeen))) {
          result.attached = true;
          result.attachedCount = Math.max(delta, fileList.length);
          result.method = method;
          break;
        }
        if (poll === maxPolls - 1 && (delta > 0 || nameSeen)) {
          result.attached = true;
          result.attachedCount = Math.max(delta, 1);
          result.method = method;
          break;
        }
      }
      if (result.attached) break;
    }
    if (!current()) return { ...result, ok: false, reason: "Attachment was interrupted." };
    if (promptText) {
      const filled = await fillPrompt({
        text: promptText,
        autoSend: Boolean(autoSend),
        expectedPageKey: startPage,
        sendReadyTimeoutMs: autoSend ? 20000 : 2000,
        sendConfirmMs: autoSend ? 20000 : SEND_CONFIRM_MS,
      });
      result.filled = filled.filled;
      result.sent = Boolean(filled.sent);
      result.fillReason = filled.reason;
      result.pageKey = filled.pageKey || startPage;
    }
    return result;
  }

  function setQuillParagraphs(input, text) {
    const fragment = document.createDocumentFragment();
    for (const line of text.split(/\r\n?|\n/)) {
      const p = document.createElement("p");
      if (line) p.textContent = line;
      else p.append(document.createElement("br"));
      fragment.append(p);
    }
    input.replaceChildren(fragment);
    input.classList.remove("ql-blank");
    try {
      const selection = getSelection();
      selection.selectAllChildren(input);
      selection.collapseToEnd();
    } catch {
      // Ignore selection failures when the side panel owns window focus.
    }
  }

  function editorMatches(input, expected) {
    const actual = normalizedText(textIn(input));
    const target = normalizedText(expected);
    if (!actual || !target) return false;
    if (actual === target || actual.includes(target)) return true;
    const head = target.slice(0, 40);
    const tail = target.slice(-40);
    return actual.includes(head) && actual.includes(tail) && actual.length >= Math.floor(target.length * 0.8);
  }

  function insert(input, text) {
    input.focus();
    if (input.tagName === "TEXTAREA") {
      const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value").set;
      setter.call(input, text);
      input.dispatchEvent(new InputEvent("input", { bubbles: true, composed: true, inputType: "insertText", data: text }));
      input.dispatchEvent(new Event("change", { bubbles: true }));
      return;
    }

    // 1. Try native execCommand("insertText") first.
    let selection;
    try {
      const range = document.createRange();
      range.selectNodeContents(input);
      selection = getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      document.execCommand("insertText", false, text);
    } catch {
      // Fall through to ClipboardEvent / Quill paragraph fallback.
    }

    // 2. Try synthetic paste event (Quill listens to paste even when window focus is in the side panel).
    if (!editorMatches(input, text)) {
      try {
        input.replaceChildren();
        const dt = new DataTransfer();
        dt.setData("text/plain", text);
        const pasteEvent = new ClipboardEvent("paste", {
          bubbles: true,
          cancelable: true,
          composed: true,
          clipboardData: dt,
        });
        input.dispatchEvent(pasteEvent);
      } catch {
        // Fall through to direct Quill <p> insertion.
      }
    }

    // 3. Direct Quill-compatible <p> paragraph insertion (never <div>, which Quill strips).
    if (!editorMatches(input, text)) {
      setQuillParagraphs(input, text);
    } else {
      input.classList.remove("ql-blank");
    }

    try {
      input.dispatchEvent(new InputEvent("beforeinput", { bubbles: true, composed: true, inputType: "insertText", data: text }));
    } catch {
      // Ignore if InputEvent constructor rejects optional fields.
    }
    input.dispatchEvent(new InputEvent("input", { bubbles: true, composed: true, inputType: "insertText", data: text }));
    input.dispatchEvent(new Event("change", { bubbles: true }));
  }

  async function fillPrompt({ text, autoSend, requireEmpty, expectedPageKey, sendReadyTimeoutMs = 2000, sendConfirmMs = SEND_CONFIRM_MS }) {
    const operation = ++fillEpoch;
    const startPage = pageKey();
    if (expectedPageKey && startPage !== expectedPageKey) {
      return { ok: false, filled: false, sent: false, reason: "The Gemini conversation changed." };
    }
    if (typeof text !== "string" || !text.trim()) {
      return { ok: false, filled: false, sent: false, reason: "There is no text to fill." };
    }
    const input = inputBox();
    if (!input) return { ok: false, filled: false, sent: false, reason: "Gemini input box not found." };
    if (autoSend && requireEmpty && textIn(input).trim()) {
      return { ok: false, filled: false, sent: false, reason: "draft_not_empty" };
    }
    if (autoSend && busy()) {
      return { ok: false, filled: false, sent: false, reason: "Gemini is already generating a reply." };
    }
    insert(input, text);
    await sleep(120);
    if (operation !== fillEpoch || pageKey() !== startPage) {
      return { ok: false, filled: false, sent: false, reason: "Filling was interrupted." };
    }
    const verified = inputBox();
    if (!verified || !editorMatches(verified, text)) {
      // Retry once with direct Quill <p> paragraphs in case Quill cleared an intermediate state.
      if (verified && verified.tagName !== "TEXTAREA") {
        setQuillParagraphs(verified, text);
        verified.dispatchEvent(new InputEvent("input", { bubbles: true, composed: true, inputType: "insertText", data: text }));
        verified.dispatchEvent(new Event("change", { bubbles: true }));
        await sleep(100);
      }
    }
    if (operation !== fillEpoch || pageKey() !== startPage) {
      return { ok: false, filled: false, sent: false, reason: "Filling was interrupted." };
    }
    const afterRetry = inputBox();
    if (!afterRetry || !editorMatches(afterRetry, text)) {
      return {
        ok: false,
        filled: false,
        sent: false,
        reason: "Gemini editor did not keep the inserted text. Click Copy and paste manually (Ctrl+V).",
      };
    }
    if (!autoSend) return { ok: true, filled: true, sent: false, reason: null, pageKey: startPage };
    const draft = textIn(afterRetry).trim();

    let button;
    const deadline = performance.now() + Math.max(2000, Number(sendReadyTimeoutMs) || 2000);
    do {
      button = first("sendButton", document, availableButton);
      if (button) break;
      await sleep(100);
    } while (performance.now() < deadline && operation === fillEpoch && pageKey() === startPage);
    if (operation !== fillEpoch || pageKey() !== startPage || busy()) {
      return { ok: false, filled: true, sent: false, reason: "Sending was interrupted. Review the Gemini draft." };
    }
    const editor = inputBox();
    if (!editor || !draft || textIn(editor).trim() !== draft) {
      return { ok: false, filled: true, sent: false, reason: "Gemini's draft changed before sending." };
    }
    const attempt = noteSend(draft, sendConfirmMs);
    const initialResponseCount = responses().length;
    function triggerSubmit(targetEditor, targetButton) {
      if (targetButton && availableButton(targetButton)) {
        targetButton.click();
      } else {
        for (const type of ["keydown", "keypress", "keyup"]) {
          targetEditor.dispatchEvent(new KeyboardEvent(type, {
            key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, cancelable: true, composed: true,
          }));
        }
      }
    }
    triggerSubmit(editor, button);
    let retried = false;
    const retryAt = performance.now() + 500;
    while (performance.now() < attempt.expires && operation === fillEpoch) {
      const current = inputBox();
      const cleared = Boolean(current && !textIn(current).trim());
      if (!cleared && !retried && pageKey() === startPage && performance.now() >= retryAt) {
        retried = true;
        if (!current || textIn(current).trim() !== draft || busy()) break;
        const retryBtn = first("sendButton", document, availableButton);
        triggerSubmit(current || editor, retryBtn);
      }
      if (cleared) {
        if (pageKey() === startPage) {
          const sentMatches = matchingUserMessages(attempt.text).filter(Boolean).length;
          if (busy() || sentMatches > attempt.previousMatches || responses().length > initialResponseCount) {
            return { ok: true, filled: true, sent: true, reason: null, pageKey: pageKey() };
          }
        } else if (forwardedToNewChat(attempt)) {
          return { ok: true, filled: true, sent: true, reason: null, pageKey: pageKey() };
        }
      }
      await sleep(50);
    }
    return { ok: false, filled: true, sent: false, reason: "Gemini did not confirm submission. Check the draft before retrying." };
  }

  function diagnostics() {
    return Object.fromEntries(Object.entries(selectors).map(([key, choices]) => [
      key,
      choices.map(selector => {
        try {
          const found = [...document.querySelectorAll(selector)];
          return { selector, count: found.length, visible: found.filter(visible).length };
        } catch (error) {
          return { selector, count: 0, visible: 0, error: error.message };
        }
      }),
    ]));
  }

  async function handle(message) {
    if (message.type === "CANCEL_PENDING_FILL") {
      fillEpoch += 1;
      pendingSend = null;
      return { ok: true };
    }
    await ready;
    if (message.type === "GET_PAGE_STATUS") {
      if (message.expectedPageKey && message.expectedPageKey !== pageKey()) {
        return { ok: false, reason: "The Gemini conversation changed.", pageKey: pageKey() };
      }
      const input = inputBox();
      const replies = responses();
      const generating = busy();
      return { ok: true, pageKey: pageKey(), generating, hasInput: Boolean(input),
        hasAttachments: Boolean(input && attachmentCount(input)), responseCount: replies.length,
        responseSettled: !generating && Boolean(latestNode && replies.at(-1) === latestNode &&
          performance.now() - stableSince >= STABLE_MS) };
    }
    if (message.type === "RUN_DOM_DIAGNOSTICS") return { ok: true, selectors: diagnostics() };
    if (message.type === "FILL_PROMPT") return fillPrompt(message);
    if (message.type === "ATTACH_FILE") return attachFile(message);
    if (message.type === "UPDATE_SELECTORS") {
      await loadSelectors();
      markHistory(outerMatches("modelResponses"));
      scheduleScan();
      return { ok: true };
    }
    if (message.expectedPageKey && message.expectedPageKey !== pageKey()) {
      return { ok: false, reason: "The Gemini conversation changed." };
    }
    if (message.type === "SCAN_LATEST") {
      scan();
      if (busy() || performance.now() - stableSince < STABLE_MS) {
        return { ok: false, reason: "Wait for the Gemini reply to finish, then scan again." };
      }
      const tasks = taskBlocks(responses().at(-1)).map(candidate => attachBlock(candidate, true).data);
      return { ok: true, pageKey: pageKey(), tasks };
    }
    if (message.type === "UPDATE_BLOCK_STATE") {
      blockStates.set(message.hash, message.state);
      for (const response of responses()) {
        for (const candidate of taskBlocks(response)) {
          const entry = blocks.get(candidate.block);
          if (entry && (message.blockId ? message.blockId === entry.data.blockId : message.hash === entry.data.hash)) {
            paintBlock(entry, message.state);
          }
        }
      }
      return { ok: true };
    }
    return { ok: false, reason: "Unknown Gemini page command." };
  }

  const ready = loadSelectors().then(() => {
    baselineUntil = performance.now() + STABLE_MS;
    scan();
    new MutationObserver(records => {
      if (records.some(({ target, addedNodes, removedNodes, type }) => {
        const element = target.nodeType === Node.ELEMENT_NODE ? target : target.parentElement;
        if (element?.closest("[data-gcb-ui]")) return false;
        if (type !== "childList") return true;
        return [...addedNodes, ...removedNodes].some(node => !node.matches?.("[data-gcb-ui]"));
      })) scheduleScan();
    }).observe(document.body, {
      childList: true, subtree: true, characterData: true, attributes: true,
      attributeFilter: ["class", "style", "hidden", "aria-busy", "aria-hidden", "data-language"],
    });
    window.navigation?.addEventListener("currententrychange", scheduleScan);
    window.addEventListener("popstate", scheduleScan);
    document.addEventListener("click", event => {
      if (event.isTrusted && event.target instanceof Element && selectors.sendButton.some(selector => {
        try {
          return availableButton(event.target.closest(selector));
        } catch {
          return false;
        }
      })) noteSend(textIn(inputBox()));
    }, true);
    document.addEventListener("keydown", event => {
      const input = inputBox();
      if (event.isTrusted && event.key === "Enter" && !event.shiftKey && !event.isComposing &&
          input?.contains(event.target)) noteSend(textIn(input));
    }, true);
    notify("PAGE_READY");
  });
  ready.catch(console.error);

  chrome.runtime.onMessage.addListener((message, sender, reply) => {
    if (sender.id !== chrome.runtime.id) return false;
    handle(message).then(reply, error => reply({ ok: false, reason: error.message }));
    return true;
  });
})();
