"""WebSocket bridge for the Sylvan Chrome Extension (always-on DOM control without CDP)."""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from typing import Any, Optional

_EXTENSION_ORIGIN_PREFIX = "chrome-extension://"
_MAX_MESSAGE_BYTES = 4 * 1024 * 1024


def _request_origin(websocket: Any) -> str:
    """Read the Origin header across websockets' new (>=13) and legacy server APIs."""
    request = getattr(websocket, "request", None)
    headers = getattr(request, "headers", None) if request is not None else None
    if headers is None:
        headers = getattr(websocket, "request_headers", None)
    if headers is None:
        return ""
    try:
        return str(headers.get("Origin", "") or "").strip()
    except Exception:
        return ""


def is_allowed_origin(origin: str, allowed_extension_ids: tuple[str, ...] = ()) -> bool:
    """Only the Sylvan Chrome extension may connect: web pages send an http(s) Origin and are refused.

    When SYLVAN_EXTENSION_ID is set (comma-separated for several profiles) the exact extension ID is pinned,
    so another installed extension cannot impersonate the bridge client either.
    """
    origin = (origin or "").strip().lower().rstrip("/")
    if not origin.startswith(_EXTENSION_ORIGIN_PREFIX):
        return False
    ext_id = origin[len(_EXTENSION_ORIGIN_PREFIX):]
    if not ext_id or "/" in ext_id:
        return False
    if allowed_extension_ids:
        return ext_id in {e.strip().lower() for e in allowed_extension_ids if e.strip()}
    return True


class BrowserExtensionBridge:
    """Local WebSocket server (127.0.0.1:9223) bridging Sylvan to its MV3 Chrome extension."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 9223,
        allowed_extension_ids: Optional[tuple[str, ...]] = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        if allowed_extension_ids is None:
            raw = os.getenv("SYLVAN_EXTENSION_ID", "")
            allowed_extension_ids = tuple(x.strip() for x in raw.split(",") if x.strip())
        self.allowed_extension_ids = allowed_extension_ids
        self._server: Any = None
        self._ws: Any = None
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}

    def is_connected(self) -> bool:
        """Return True when a Chrome extension client is actively connected."""
        if self._ws is None:
            return False
        closed = getattr(self._ws, "closed", None)
        if closed is not None:
            return not bool(closed)
        state = getattr(self._ws, "state", None)
        if state is not None:
            # Not str(state): from Python 3.11 on, that gives "1" instead of "State.OPEN".
            return str(getattr(state, "name", state)).upper() == "OPEN"
        return True

    async def _handle_client(self, websocket: Any) -> None:
        origin = _request_origin(websocket)
        if not is_allowed_origin(origin, self.allowed_extension_ids):
            # Refuse before the client can replace the real extension or receive any command.
            try:
                await websocket.close(code=1008, reason="Origin not allowed")
            except Exception:
                pass
            return
        self._ws = websocket
        try:
            async for raw in websocket:
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                req_id = str(msg.get("id", "") or "")
                if req_id and req_id in self._pending:
                    fut = self._pending.pop(req_id)
                    if not fut.done():
                        result = msg.get("result")
                        if not isinstance(result, dict):
                            result = {"status": "error", "detail": "Invalid extension response."}
                        fut.set_result(result)
        except Exception:
            pass
        finally:
            if self._ws is websocket:
                self._ws = None
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_result({"status": "error", "detail": "Chrome extension disconnected."})
            self._pending.clear()

    async def start(self) -> bool:
        """Start listening for the Sylvan Chrome extension."""
        if self._server is not None:
            return True
        try:
            import websockets

            self._server = await websockets.serve(
                self._handle_client,
                self.host,
                self.port,
                max_size=_MAX_MESSAGE_BYTES,
            )
            return True
        except Exception:
            self._server = None
            return False

    async def stop(self) -> None:
        """Stop the WebSocket server and fail any pending requests."""
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_result({"status": "error", "detail": "Extension bridge stopped."})
        self._pending.clear()
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None
        if self._server is not None:
            try:
                self._server.close()
                await self._server.wait_closed()
            except Exception:
                pass
            self._server = None

    async def request(
        self,
        action: str,
        params: Optional[dict[str, Any]] = None,
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        """Send an RPC action to the connected Chrome extension and await its JSON result."""
        if not self.is_connected():
            return {"status": "error", "detail": "Sylvan Chrome extension is not connected."}
        req_id = uuid.uuid4().hex[:10]
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = fut
        payload = json.dumps({"id": req_id, "action": action, "params": params or {}})
        try:
            await self._ws.send(payload)
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            self._pending.pop(req_id, None)
            return {"status": "error", "detail": f"Chrome extension timed out on '{action}'."}
        except Exception as exc:
            self._pending.pop(req_id, None)
            return {"status": "error", "detail": f"Chrome extension error: {exc}"}

    async def list_tabs(self) -> dict[str, Any]:
        return await self.request("list_tabs")

    async def switch_tab(self, query: str) -> dict[str, Any]:
        return await self.request("switch_tab", {"query": query})

    async def navigate(self, url: str, new_tab: bool = False) -> dict[str, Any]:
        return await self.request("navigate", {"url": url, "new_tab": bool(new_tab)})

    async def get_url(self) -> dict[str, Any]:
        return await self.request("get_url")

    async def extract_links(self, max_links: int = 25) -> dict[str, Any]:
        return await self.request("extract_links", {"max_links": int(max_links)})

    async def get_dom_elements(self, max_elements: int = 80) -> dict[str, Any]:
        return await self.request("get_dom_elements", {"max_elements": int(max_elements)})

    async def click_dom(self, element_id: int) -> dict[str, Any]:
        return await self.request("click_dom", {"element_id": int(element_id)})

    async def type_dom(self, element_id: int, text: str, press_enter: bool = False) -> dict[str, Any]:
        return await self.request(
            "type_dom",
            {"element_id": int(element_id), "text": text, "press_enter": bool(press_enter)},
        )

    async def get_page_text(self, max_chars: int = 5000) -> dict[str, Any]:
        return await self.request("get_page_text", {"max_chars": int(max_chars)})

    async def scroll(self, direction: str = "down") -> dict[str, Any]:
        return await self.request("scroll", {"direction": direction})
