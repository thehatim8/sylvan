chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  const { action, params = {} } = msg || {};
  try {
    if (action === "get_page_text") {
      const limit = Math.max(500, Math.min(8000, Number(params.max_chars || 5000)));
      const text = ((document.body && document.body.innerText) || "")
        .replace(/\n{3,}/g, "\n\n")
        .trim()
        .slice(0, limit);
      sendResponse({ status: "ok", title: document.title || "", url: location.href || "", text });
      return true;
    }

    if (action === "extract_links") {
      const limit = Math.max(1, Math.min(100, Number(params.max_links || 25)));
      const links = [];
      const seen = new Set();
      for (const a of document.querySelectorAll("a[href]")) {
        if (links.length >= limit) break;
        const href = (a.href || "").trim();
        if (!href.startsWith("http://") && !href.startsWith("https://")) continue;
        const style = window.getComputedStyle(a);
        if (style.display === "none" || style.visibility === "hidden") continue;
        const text = (a.innerText || a.getAttribute("aria-label") || "").replace(/\s+/g, " ").trim().slice(0, 120);
        if (!text || seen.has(href)) continue;
        seen.add(href);
        links.push({ text, href });
      }
      sendResponse({ status: "ok", title: document.title || "", url: location.href || "", links });
      return true;
    }

    if (action === "get_dom_elements") {
      const maxCount = Number(params.max_elements || 80);
      const vw = window.innerWidth || 1920;
      const vh = window.innerHeight || 1080;
      document.querySelectorAll("[data-sylvan-id]").forEach((el) => el.removeAttribute("data-sylvan-id"));
      const selector = 'a,button,input,textarea,select,[role="button"],[role="link"],[role="tab"],[contenteditable="true"],[aria-label]';
      const elements = [];
      let nextId = 1;
      for (const el of document.querySelectorAll(selector)) {
        if (elements.length >= maxCount) break;
        const style = window.getComputedStyle(el);
        if (style.display === "none" || style.visibility === "hidden" || style.opacity === "0") continue;
        const rect = el.getBoundingClientRect();
        if (rect.width < 4 || rect.height < 4) continue;
        if (rect.bottom < 0 || rect.top > vh || rect.right < 0 || rect.left > vw) continue;
        const text = (el.innerText || el.value || "").replace(/\s+/g, " ").trim().slice(0, 80);
        const aria = (el.getAttribute("aria-label") || "").trim().slice(0, 60);
        const placeholder = (el.getAttribute("placeholder") || "").trim().slice(0, 60);
        if (!text && !aria && !placeholder && el.tagName !== "INPUT" && el.tagName !== "TEXTAREA") continue;
        const id = nextId++;
        el.setAttribute("data-sylvan-id", String(id));
        elements.push({ id, tag: el.tagName.toLowerCase(), type: el.getAttribute("type") || el.getAttribute("role") || "", text, aria, placeholder });
      }
      sendResponse({ status: "ok", title: document.title || "", url: location.href || "", elements });
      return true;
    }

    if (action === "click_dom") {
      const id = Number(params.element_id);
      const el = document.querySelector(`[data-sylvan-id="${id}"]`);
      if (!el) {
        sendResponse({ status: "error", detail: `DOM element ${id} not found. Run browser_get_dom_elements first.` });
        return true;
      }
      el.click();
      sendResponse({ status: "ok", detail: `Clicked DOM element [${id}].` });
      return true;
    }

    if (action === "type_dom") {
      const id = Number(params.element_id);
      const el = document.querySelector(`[data-sylvan-id="${id}"]`);
      if (!el) {
        sendResponse({ status: "error", detail: `DOM element ${id} not found. Run browser_get_dom_elements first.` });
        return true;
      }
      el.focus();
      const text = String(params.text || "");
      if ("value" in el && (el.tagName === "INPUT" || el.tagName === "TEXTAREA")) {
        el.value = text;
        el.dispatchEvent(new Event("input", { bubbles: true }));
        el.dispatchEvent(new Event("change", { bubbles: true }));
      } else {
        document.execCommand("insertText", false, text);
      }
      if (params.press_enter) {
        const opts = { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, cancelable: true };
        const notCancelled = el.dispatchEvent(new KeyboardEvent("keydown", opts));
        el.dispatchEvent(new KeyboardEvent("keypress", opts));
        el.dispatchEvent(new KeyboardEvent("keyup", opts));
        // Synthetic key events are untrusted and don't submit forms natively; submit explicitly when possible.
        if (notCancelled && el.form && typeof el.form.requestSubmit === "function") {
          el.form.requestSubmit();
        }
      }
      sendResponse({ status: "ok", detail: `Typed ${text.length} chars into DOM element [${id}].` });
      return true;
    }

    if (action === "scroll") {
      const dir = String(params.direction || "down").toLowerCase();
      window.scrollBy(0, dir === "up" ? -600 : 600);
      sendResponse({ status: "ok", detail: `Scrolled ${dir} in Chrome.` });
      return true;
    }

    sendResponse({ status: "error", detail: `Unknown action '${action}'.` });
  } catch (err) {
    sendResponse({ status: "error", detail: String(err) });
  }
  return true;
});
