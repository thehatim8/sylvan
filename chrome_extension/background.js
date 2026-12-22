const BRIDGE_URL = "ws://127.0.0.1:9223";
let ws = null;

function connectBridge() {
  if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) {
    return;
  }
  try {
    ws = new WebSocket(BRIDGE_URL);
  } catch (_e) {
    setTimeout(connectBridge, 3000);
    return;
  }

  ws.onmessage = async (event) => {
    let req;
    try {
      req = JSON.parse(event.data);
    } catch (_e) {
      return;
    }
    const { id, action, params = {} } = req;
    let result;
    try {
      result = await handleAction(action, params);
    } catch (err) {
      result = { status: "error", detail: String(err) };
    }
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ id, result }));
    }
  };

  ws.onclose = () => {
    ws = null;
    setTimeout(connectBridge, 2500);
  };

  ws.onerror = () => {
    try {
      ws.close();
    } catch (_e) {}
  };
}

async function getActiveTab() {
  const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
  return tabs && tabs.length ? tabs[0] : null;
}

async function sendToActiveTab(action, params) {
  const tab = await getActiveTab();
  if (!tab || !tab.id) {
    return { status: "error", detail: "No active Chrome tab." };
  }
  return await chrome.tabs.sendMessage(tab.id, { action, params });
}

async function handleAction(action, params) {
  if (action === "list_tabs") {
    const tabs = await chrome.tabs.query({ currentWindow: true });
    return {
      status: "ok",
      source: "extension",
      tabs: tabs.map((t, idx) => ({
        index: idx + 1,
        title: (t.title || "").slice(0, 80),
        url: (t.url || "").slice(0, 140),
        active: Boolean(t.active),
      })),
    };
  }

  if (action === "switch_tab") {
    const query = String(params.query || "").trim();
    const tabs = await chrome.tabs.query({ currentWindow: true });
    let target = null;
    if (/^\d+$/.test(query)) {
      const idx = parseInt(query, 10) - 1;
      if (idx >= 0 && idx < tabs.length) target = tabs[idx];
    }
    if (!target) {
      const needle = query.toLowerCase();
      target = tabs.find(
        (t) =>
          (t.title || "").toLowerCase().includes(needle) ||
          (t.url || "").toLowerCase().includes(needle)
      );
    }
    if (!target || !target.id) {
      return { status: "error", detail: `No Chrome tab matching '${query}'.` };
    }
    const alreadyActive = Boolean(target.active);
    if (!alreadyActive) {
      await chrome.tabs.update(target.id, { active: true });
    }
    return {
      status: "ok",
      already_active: alreadyActive,
      window: target.title || "",
      detail: alreadyActive
        ? `Already on Chrome tab '${target.title}'.`
        : `Switched to tab '${target.title}' (${target.url}).`,
    };
  }

  if (action === "navigate") {
    let url = String(params.url || "").trim();
    if (!url.includes("://") && !/^(about|chrome|edge|file|data):/i.test(url)) {
      url = `https://${url}`;
    }
    let tab;
    if (params.new_tab) {
      tab = await chrome.tabs.create({ url, active: true });
    } else {
      const cur = await getActiveTab();
      tab = cur && cur.id ? await chrome.tabs.update(cur.id, { url }) : await chrome.tabs.create({ url, active: true });
    }
    return {
      status: "ok",
      window: tab.title || "",
      detail: `Navigated to ${url}.`,
    };
  }

  if (action === "get_url") {
    const tab = await getActiveTab();
    if (!tab) return { status: "error", detail: "No active Chrome tab." };
    return { status: "ok", url: tab.url || "", title: tab.title || "", source: "extension" };
  }

  return await sendToActiveTab(action, params);
}

connectBridge();
