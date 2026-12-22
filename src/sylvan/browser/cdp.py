"""Structured text/DOM control over Chrome via Playwright CDP (no screenshot guessing)."""

from __future__ import annotations

import asyncio
import socket
from typing import Any, Optional
from urllib.parse import urlparse

_DOM_SCAN_JS = """(maxCount) => {
  const vw = window.innerWidth || 1920;
  const vh = window.innerHeight || 1080;
  document.querySelectorAll('[data-sylvan-id]').forEach(el => el.removeAttribute('data-sylvan-id'));
  const selector = [
    'a', 'button', 'input', 'textarea', 'select',
    '[role="button"]', '[role="link"]', '[role="tab"]', '[role="menuitem"]',
    '[contenteditable="true"]', '[aria-label]'
  ].join(',');
  const results = [];
  let nextId = 1;
  for (const el of document.querySelectorAll(selector)) {
    if (results.length >= maxCount) break;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') continue;
    const rect = el.getBoundingClientRect();
    if (rect.width < 4 || rect.height < 4) continue;
    if (rect.bottom < 0 || rect.top > vh || rect.right < 0 || rect.left > vw) continue;
    const text = (el.innerText || el.value || '').replace(/\\s+/g, ' ').trim().slice(0, 80);
    const aria = (el.getAttribute('aria-label') || '').trim().slice(0, 60);
    const placeholder = (el.getAttribute('placeholder') || '').trim().slice(0, 60);
    if (!text && !aria && !placeholder && el.tagName !== 'INPUT' && el.tagName !== 'TEXTAREA') continue;
    const id = nextId++;
    el.setAttribute('data-sylvan-id', String(id));
    results.push({
      id,
      tag: el.tagName.toLowerCase(),
      type: el.getAttribute('type') || el.getAttribute('role') || '',
      text,
      aria,
      placeholder,
    });
  }
  return { title: document.title, url: location.href, elements: results };
}"""


class ChromeCDPController:
    """Connects to Chrome over CDP (port 9222) for exact DOM & tab control."""

    def __init__(self, cdp_url: str = "http://127.0.0.1:9222") -> None:
        self.cdp_url = cdp_url
        self._pw: Any = None
        self._browser: Any = None
        self._active_page: Any = None

    def _is_cdp_port_open(self) -> bool:
        """Fast (~5ms) TCP check so we never wait 500ms+ on Playwright when CDP is off."""
        parsed = urlparse(self.cdp_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 9222
        try:
            with socket.create_connection((host, port), timeout=0.05):
                return True
        except OSError:
            return False

    async def _connect(self) -> tuple[Optional[Any], Optional[str]]:
        if self._browser is not None and self._browser.is_connected():
            return self._browser, None

        port_open = await asyncio.to_thread(self._is_cdp_port_open)
        if not port_open:
            self._browser = None
            return (
                None,
                "Chrome CDP is not active on port 9222. Launch Chrome with "
                "--remote-debugging-port=9222 on a separate profile (ask Sylvan to open 'Sylvan Chrome'), "
                "or install the Sylvan Chrome extension for your normal profile.",
            )

        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            return None, f"Playwright not installed: {exc}"

        try:
            if self._pw is None:
                self._pw = await async_playwright().start()
            self._browser = await self._pw.chromium.connect_over_cdp(self.cdp_url)
            return self._browser, None
        except Exception:
            self._browser = None
            return (
                None,
                "Chrome CDP is not active on port 9222. Launch Chrome with "
                "--remote-debugging-port=9222 on a separate profile (ask Sylvan to open 'Sylvan Chrome'), "
                "or install the Sylvan Chrome extension for your normal profile.",
            )

    def _all_pages(self, browser: Any) -> list[Any]:
        pages: list[Any] = []
        for ctx in browser.contexts:
            for p in ctx.pages:
                if not p.is_closed():
                    pages.append(p)
        return pages

    async def _get_active_page(self) -> tuple[Optional[Any], Optional[str]]:
        browser, err = await self._connect()
        if err or browser is None:
            return None, err
        pages = self._all_pages(browser)
        if not pages:
            return None, "No open tabs in Chrome."
        if self._active_page is not None and not self._active_page.is_closed() and self._active_page in pages:
            return self._active_page, None
        self._active_page = pages[-1]
        return self._active_page, None

    async def list_tabs(self) -> dict[str, Any]:
        browser, err = await self._connect()
        if err or browser is None:
            return {"status": "error", "detail": err}
        pages = self._all_pages(browser)
        tabs = []
        for idx, p in enumerate(pages, start=1):
            try:
                title = await p.title()
            except Exception:
                title = ""
            tabs.append({"index": idx, "title": title[:80], "url": p.url[:120]})
        return {"status": "ok", "tabs": tabs}

    async def switch_tab(self, query: str) -> dict[str, Any]:
        browser, err = await self._connect()
        if err or browser is None:
            return {"status": "error", "detail": err}
        pages = self._all_pages(browser)
        if not pages:
            return {"status": "error", "detail": "No open tabs."}

        target_page = None
        if query.strip().isdigit():
            idx = int(query.strip()) - 1
            if 0 <= idx < len(pages):
                target_page = pages[idx]
        if target_page is None:
            needle = query.strip().lower()
            for p in pages:
                try:
                    title = (await p.title()).lower()
                except Exception:
                    title = ""
                if needle in title or needle in p.url.lower():
                    target_page = p
                    break

        if target_page is None:
            return {"status": "error", "detail": f"No Chrome tab matching '{query}'."}

        already_active = target_page == self._active_page
        self._active_page = target_page
        await target_page.bring_to_front()
        return {
            "status": "ok",
            "already_active": already_active,
            "detail": f"Switched to tab '{await target_page.title()}' ({target_page.url}).",
        }

    async def navigate(self, url: str, new_tab: bool = False) -> dict[str, Any]:
        browser, err = await self._connect()
        if err or browser is None:
            return {"status": "error", "detail": err}
        target_url = url.strip()
        if "://" not in target_url and not target_url.lower().startswith(("about:", "chrome:", "edge:", "file:", "data:")):
            target_url = f"https://{target_url}"

        if new_tab or not self._all_pages(browser):
            ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
            page = await ctx.new_page()
            self._active_page = page
        else:
            page, err = await self._get_active_page()
            if err or page is None:
                return {"status": "error", "detail": err}

        await page.goto(target_url, wait_until="domcontentloaded", timeout=15000)
        try:
            await page.wait_for_load_state("networkidle", timeout=3000)
        except Exception:
            pass
        await page.bring_to_front()
        title = await page.title()
        return {
            "status": "ok",
            "window": title,
            "page_ready": True,
            "detail": f"Navigated to {page.url} ({title}).",
        }

    async def get_dom_elements(self, max_elements: int = 80) -> dict[str, Any]:
        page, err = await self._get_active_page()
        if err or page is None:
            return {"status": "error", "detail": err}
        data = await page.evaluate(_DOM_SCAN_JS, max_elements)
        return {"status": "ok", **data}

    async def click_dom(self, element_id: int) -> dict[str, Any]:
        page, err = await self._get_active_page()
        if err or page is None:
            return {"status": "error", "detail": err}
        loc = page.locator(f'[data-sylvan-id="{int(element_id)}"]').first
        if await loc.count() == 0:
            return {"status": "error", "detail": f"DOM element {element_id} not found. Run browser_get_dom_elements first."}
        await loc.click(timeout=5000)
        return {"status": "ok", "detail": f"Clicked DOM element [{element_id}]."}

    async def get_url(self) -> dict[str, Any]:
        """Return the active Chrome tab's exact URL and title."""
        page, err = await self._get_active_page()
        if err or page is None:
            return {"status": "error", "detail": err}
        try:
            title = await page.title()
        except Exception:
            title = ""
        return {"status": "ok", "url": page.url or "", "title": title}

    async def extract_links(self, max_links: int = 25) -> dict[str, Any]:
        """Extract visible http/https links with anchor text from the active Chrome tab."""
        page, err = await self._get_active_page()
        if err or page is None:
            return {"status": "error", "detail": err}
        limit = max(1, min(100, int(max_links)))
        data = await page.evaluate(
            """(limit) => {
                const links = [];
                const seen = new Set();
                for (const a of document.querySelectorAll('a[href]')) {
                    if (links.length >= limit) break;
                    const href = (a.href || '').trim();
                    if (!href.startsWith('http://') && !href.startsWith('https://')) continue;
                    const style = window.getComputedStyle(a);
                    if (style.display === 'none' || style.visibility === 'hidden') continue;
                    const rect = a.getBoundingClientRect();
                    if (rect.width < 2 || rect.height < 2) continue;
                    const text = (a.innerText || a.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim().slice(0, 120);
                    if (!text || seen.has(href)) continue;
                    seen.add(href);
                    links.push({ text, href });
                }
                return { title: document.title || '', url: location.href || '', links };
            }""",
            limit,
        )
        return {"status": "ok", **data}

    async def get_page_text(self, max_chars: int = 5000) -> dict[str, Any]:
        """Extract visible readable text from the active Chrome tab."""
        page, err = await self._get_active_page()
        if err or page is None:
            return {"status": "error", "detail": err}
        data = await page.evaluate(
            """(limit) => ({
                title: document.title || '',
                url: location.href || '',
                text: ((document.body && document.body.innerText) || '').replace(/\\n{3,}/g, '\\n\\n').trim().slice(0, limit)
            })""",
            int(max_chars),
        )
        return {"status": "ok", **data}

    async def type_dom(self, element_id: int, text: str, press_enter: bool = False) -> dict[str, Any]:
        page, err = await self._get_active_page()
        if err or page is None:
            return {"status": "error", "detail": err}
        loc = page.locator(f'[data-sylvan-id="{int(element_id)}"]').first
        if await loc.count() == 0:
            return {"status": "error", "detail": f"DOM element {element_id} not found. Run browser_get_dom_elements first."}
        await loc.click(timeout=5000)
        try:
            await loc.fill(text, timeout=3000)
        except Exception:
            # Fallback for contenteditable editors (ChatGPT ProseMirror, WhatsApp Web, Discord, Notion)
            await page.keyboard.insert_text(text)
        if press_enter:
            await page.keyboard.press("Enter")
        return {"status": "ok", "detail": f"Typed {len(text)} chars into DOM element [{element_id}]."}

    async def scroll(self, direction: str = "down") -> dict[str, Any]:
        page, err = await self._get_active_page()
        if err or page is None:
            return {"status": "error", "detail": err}
        delta = 600 if direction.lower() == "down" else -600
        await page.mouse.wheel(0, delta)
        return {"status": "ok", "detail": f"Scrolled {direction} in Chrome."}

    async def close(self) -> None:
        if self._pw is not None:
            try:
                await self._pw.stop()
            except Exception:
                pass
            self._pw = None
            self._browser = None
