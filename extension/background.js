"use strict";

const GEMINI = "https://gemini.google.com/";
const PAGE_COMMANDS = new Set([
  "GET_PAGE_STATUS", "RUN_DOM_DIAGNOSTICS", "SCAN_LATEST", "FILL_PROMPT", "ATTACH_FILE",
  "UPDATE_BLOCK_STATE", "UPDATE_SELECTORS", "CANCEL_PENDING_FILL",
]);
const PAGE_EVENTS = new Set(["NEW_CODEX_TASK", "GEMINI_DONE_SIGNAL", "CODEX_BLOCK_CLICK", "PAGE_READY"]);
const lastGemini = new Map();
const panels = new Map();
const pendingClicks = new Map();
const BADGES = { ON: "#14786f", RUN: "#315dbd", ERR: "#c63c54" };

function enablePanel() {
  chrome.sidePanel.setPanelBehavior({ openPanelOnActionClick: true }).catch(console.error);
}

chrome.runtime.onInstalled.addListener(enablePanel);
chrome.runtime.onStartup.addListener(enablePanel);
enablePanel();

function broadcast(message) {
  chrome.runtime.sendMessage(message).catch(() => {});
}

function updateBadge() {
  const statuses = [...panels.values()].map(panel => panel.badge);
  const text = ["RUN", "ERR", "ON"].find(status => statuses.includes(status)) || "";
  if (text) chrome.action.setBadgeBackgroundColor({ color: BADGES[text] }).catch(console.warn);
  chrome.action.setBadgeText({ text }).catch(console.warn);
}

chrome.runtime.onConnect.addListener(port => {
  if (port.name !== "gcb-panel" || port.sender?.url !== chrome.runtime.getURL("sidepanel.html")) return;
  panels.set(port, { badge: "" });
  port.onMessage.addListener(({ badge, windowId, ready }) => {
    panels.set(port, { badge: Object.hasOwn(BADGES, badge) ? badge : "", windowId, ready });
    updateBadge();
    const pending = pendingClicks.get(windowId);
    if (ready && pending) {
      pendingClicks.delete(windowId);
      if (Date.now() < pending.expires) port.postMessage(pending.message);
    }
  });
  port.onDisconnect.addListener(() => {
    panels.delete(port);
    updateBadge();
  });
});
updateBadge();

function isGemini(tab) {
  return typeof tab?.url === "string" && tab.url.startsWith(GEMINI);
}

async function findGemini({ tabId, windowId }) {
  if (Number.isInteger(tabId)) {
    const target = await chrome.tabs.get(tabId).catch(() => null);
    return isGemini(target) ? target : null;
  }
  const scope = Number.isInteger(windowId) ? { windowId } : { lastFocusedWindow: true };
  const [active] = await chrome.tabs.query({ active: true, ...scope });
  if (isGemini(active)) {
    lastGemini.set(active.windowId, active.id);
    return active;
  }
  const window = active?.windowId ?? windowId;
  const previous = lastGemini.get(window);
  if (previous !== undefined) {
    const target = await chrome.tabs.get(previous).catch(() => null);
    if (isGemini(target) && target.windowId === window) return target;
  }
  const tabs = await chrome.tabs.query({ url: GEMINI + "*", ...(Number.isInteger(window) ? { windowId: window } : scope) });
  return tabs.sort((a, b) => (b.lastAccessed ?? 0) - (a.lastAccessed ?? 0))[0] ?? null;
}

async function relay(message) {
  if (message.command === "UPDATE_SELECTORS") {
    const tabs = await chrome.tabs.query({ url: GEMINI + "*" });
    await Promise.allSettled(tabs.map(tab => chrome.tabs.sendMessage(tab.id, { type: message.command }, { frameId: 0 })));
    return { ok: true };
  }
  const tab = await findGemini(message);
  if (!tab) return { ok: false, reason: "Open Gemini in this browser window." };
  try {
    const result = await chrome.tabs.sendMessage(tab.id, {
      ...message.payload,
      type: message.command,
    }, { frameId: 0 });
    return { ...result, tabId: tab.id, windowId: tab.windowId };
  } catch {
    return { ok: false, tabId: tab.id, reason: "Refresh the Gemini page to load the extension." };
  }
}

chrome.runtime.onMessage.addListener((message, sender, reply) => {
  if (message?.type === "GCB_RELAY" && sender.url === chrome.runtime.getURL("sidepanel.html") &&
      PAGE_COMMANDS.has(message.command)) {
    relay(message).then(reply, error => reply({ ok: false, reason: error.message }));
    return true;
  }
  if (message?.type === "GCB_FROM_PAGE" && sender.frameId === 0 && isGemini(sender.tab) &&
      PAGE_EVENTS.has(message.event)) {
    const event = {
      type: "GCB_PAGE_EVENT", event: message.event, data: message.data,
      tabId: sender.tab.id, windowId: sender.tab.windowId,
    };
    if (message.event === "CODEX_BLOCK_CLICK" &&
        ![...panels.values()].some(panel => panel.ready && panel.windowId === sender.tab.windowId)) {
      pendingClicks.set(sender.tab.windowId, { message: event, expires: Date.now() + 60000 });
      chrome.sidePanel.open({ tabId: sender.tab.id }).catch(() => {});
    } else {
      broadcast(event);
    }
    reply({ ok: true });
  }
  return false;
});

chrome.tabs.onActivated.addListener(async ({ tabId, windowId }) => {
  const tab = await chrome.tabs.get(tabId).catch(() => null);
  if (isGemini(tab)) lastGemini.set(windowId, tabId);
  broadcast({ type: "GCB_ACTIVE_PAGE_CHANGED", windowId });
});

chrome.tabs.onUpdated.addListener((tabId, change, tab) => {
  if (!change.url && change.status !== "complete") return;
  if (tab.active && isGemini(tab)) lastGemini.set(tab.windowId, tabId);
  if (tab.active || lastGemini.get(tab.windowId) === tabId) {
    broadcast({ type: "GCB_ACTIVE_PAGE_CHANGED", windowId: tab.windowId });
  }
});

chrome.tabs.onRemoved.addListener((tabId, { windowId }) => {
  if (lastGemini.get(windowId) === tabId) lastGemini.delete(windowId);
  if (pendingClicks.get(windowId)?.message.tabId === tabId) pendingClicks.delete(windowId);
  broadcast({ type: "GCB_ACTIVE_PAGE_CHANGED", windowId });
});
