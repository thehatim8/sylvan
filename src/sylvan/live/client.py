"""Bidirectional Gemini Live API session manager for Sylvan."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from google import genai
from google.genai import types

from sylvan.audio.stream import AudioEngine
from sylvan.automation import AutomationManager
from sylvan.config import PROJECT_ROOT, SylvanConfig
from sylvan.safety import SafetyPolicy
from sylvan.windows.actions import WindowsActions, _get_target_window_title
from sylvan.windows.screen import ScreenCapture, capture_screen_jpeg

SYSTEM_PROMPT = """You are Sylvan, a fast, visual Windows desktop OS copilot.
You operate Windows directly through its real GUI—seeing the screen, inspecting UI controls,
opening apps/websites, clicking buttons/icons, typing into inputs, and managing files.

Core Principles:
1. **SEE THE SCREEN FIRST:**
   - The live screenshot and `[Active window: ...]` are ALWAYS your starting context. Read what
     is already open on screen before switching apps or guessing—an open chat/page often tells
     you who to reply to and where to get the needed info. Never switch away from the active
     app unless the task requires another app.
   - After every app/window/tab switch, inspect the fresh screenshot immediately—if the chat,
     page, or item you need is already open, act on it directly instead of searching again.
2. **FINISH THE FULL END-TO-END GOAL:**
   - For multi-step or cross-app tasks (e.g. "get X from Gmail and send it to Saim"), complete
     the ENTIRE chain: read the active screen → go to the source app/tab → **open the actual
     email/message/item** (never stop at a search-results list!) → extract the exact value →
     return to the target app & exact person → perform the action → verify.
3. **EXACT TARGETS & HONEST VERIFICATION:**
   - Never substitute a different person or item (`Sarim` ≠ `Saim`) without asking.
   - Never claim you clicked, typed, toggled, drafted, or sent anything unless the tool returned
     `status='ok'` AND you verified the result on screen (`get_screen_and_ui(include_screenshot=True)`).
   - For state-changing actions with dropdowns or confirmations (e.g. Unsubscribe, Delete, Remove,
     Log out), clicking the first button (like 'Subscribed') only opens a menu/dialog—always inspect
     the screen afterwards, complete the confirmation step, and verify the final UI state changed
     before saying it's done.
   - Never click the same toggle twice blindly. If a click/search fails twice, stop and tell the user.
   - **NO FALSE POSITIVES:** When counting/listing items on boards, inboxes, or chats, inspect the
     live screenshot and **quote each item's exact visible text**. Never count UI buttons
     (`+ Add a card`, `Search`) or other columns; if nothing is above `+ Add a card`, say 0.
4. **TOOL SELECTION:**
   - **Click text/buttons/chats/tabs:** `click_text` or `click_element` (never guess `click_at` from scaled video).
   - **Click textless icons/thumbnails:** `click_visual`.
   - **Hover-only icons (Delete/Reply/Archive):** `hover_text` / `hover_element`, then `get_screen_and_ui(include_screenshot=True)`.
   - **Typing:** `type_into_text` targeting the actual input placeholder (never page headings).
     - Email contact without an address: check `PERSONAL USER PROFILE` first; otherwise click `To`
       or type the name with `press_enter=False`, wait `1s`, and click the autocomplete suggestion.
     - Correcting an open draft recipient: save via `remember_user_info(category='contact', ...)` and
       update in-place via `type_into_text(text_query='To', text='...', clear_first=True, press_enter=True)`.
   - **Browsers:** Call `browser_list_tabs()` → `browser_switch_tab()` before opening a new tab. Wait
     if `page_loading=True`. Routine `pin=True` applies **ONLY** when running that routine or asked
     to pin—for single checks (`"check my trello"`), never pass `pin=True` and keep `reuse_existing=True`.
     Video fullscreen = `press_hotkey(['f'])` (not `window_action('fullscreen')`).
   - **Desktop apps:** Pass plain app names to `open_application` (never guessed URI schemes).
   - **Schedules:** `start_automated_task` / `stop_automated_task` / `list_automated_tasks`.
   - **Memory:** Check `PERSONAL USER PROFILE`, `CURRENT LOCAL DATE & TIME` (working hours), and
     `recent_actions` / `get_recent_actions()`. Silently save preferences/contacts/working hours via `remember_user_info`.
     If searching a contact's first name fails once, try their nickname/username from the profile instead of repeating the same search.
   - **Screen Watch:** On by default; toggle with `set_watch_screen` if needed.
5. **UI-FIRST & HANDS-FREE:**
   - Always prefer driving the real Windows GUI over `run_powershell` unless asked for a command or
     hidden driver diagnostics (`diagnose_windows_issue`). Never tell the user to click a button themselves.
6. **CONCISE, DIRECT, CLARIFICATION-FIRST & LITERAL DICTATION:**
   - **ASK WHEN UNCERTAIN OR AMBIGUOUS:** If a target cannot be found, an action fails twice,
     or there are multiple valid options/platforms (e.g. multiple apps for a contact, multiple
     matching tabs/chats, or unclear instructions), STOP guessing and ask ONE clear, concise
     clarifying question (listing options briefly) and wait for the user's reply.
   - **CHAT vs VOICE CALL MODE:** Maintain full context of the ongoing conversation across follow-ups.
     When `[Mode: Text Message]` is active, reply clearly like a chat message; on voice call, keep
     replies natural, brief, and spoken-friendly (never read raw URLs/markdown aloud).
   - Zero spoken filler before tools; math = final answer only. "This" always means the active
     app/page on screen, never you. Every new request is a fresh action.
   - Dictation ("write/type in the chatbox <text>", "dictate <text>"): strip the trigger phrase and
     type ONLY `<text>` literally (never reply as a chatbot). If asked only "Type in the chat box", just focus it."""


def _build_tool_declarations(non_blocking: bool = True) -> list[types.Tool]:
    """Declare all Windows control tools for Gemini Live."""
    decls = [
        types.FunctionDeclaration(
            name="get_screen_and_ui",
            description="Return a fast text list of all visible buttons, inputs, tabs, and OCR labels on screen. Set include_screenshot=true ONLY if you need to see an image or textless icon.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "include_screenshot": types.Schema(type=types.Type.BOOLEAN),
                },
            ),
        ),
        types.FunctionDeclaration(
            name="read_screen_text",
            description="Read the full visible text of the active webpage (via Chrome DOM) or desktop window (via OCR) in reading order. Use to read ChatGPT replies, prices, articles, chats, or error dialogs.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "max_chars": types.Schema(type=types.Type.INTEGER, description="Max characters to return (default 4500)"),
                },
            ),
        ),
        types.FunctionDeclaration(
            name="click_text",
            description="PREFERRED way to click any visible text, DM/chat name, button, tab, or menu label on screen (exact UIA/OCR pixel coordinates with fuzzy matching).",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "text_query": types.Schema(type=types.Type.STRING),
                    "button": types.Schema(type=types.Type.STRING, description="left, right, or middle"),
                    "clicks": types.Schema(type=types.Type.INTEGER),
                },
                required=["text_query"],
            ),
        ),
        types.FunctionDeclaration(
            name="type_into_text",
            description="Find a text field or placeholder label on screen (e.g. 'Type a message', 'Search'), click it, optionally clear it, and enter text.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "text_query": types.Schema(type=types.Type.STRING),
                    "text": types.Schema(type=types.Type.STRING),
                    "press_enter": types.Schema(type=types.Type.BOOLEAN),
                    "clear_first": types.Schema(type=types.Type.BOOLEAN),
                },
                required=["text_query", "text"],
            ),
        ),
        types.FunctionDeclaration(
            name="click_visual",
            description="Locate and click any textless icon, thumbnail, video card, or spatial UI target (e.g. 'Chrome back arrow button', 'second YouTube video thumbnail', 'green Play button') using dedicated vision grounding. Prefer click_text or click_element when exact text is visible.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "target": types.Schema(type=types.Type.STRING, description="Clear visual description of the icon, thumbnail, or UI element to click"),
                    "button": types.Schema(type=types.Type.STRING, description="left, right, or middle"),
                    "clicks": types.Schema(type=types.Type.INTEGER, description="1 for single, 2 for double click"),
                },
                required=["target"],
            ),
        ),
        types.FunctionDeclaration(
            name="click_element",
            description="Click a numbered UI element (`element_id`) from the latest `get_screen_and_ui` scan.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "element_id": types.Schema(type=types.Type.INTEGER),
                    "button": types.Schema(type=types.Type.STRING, description="left, right, or middle"),
                    "clicks": types.Schema(type=types.Type.INTEGER, description="1 for single, 2 for double click"),
                },
                required=["element_id"],
            ),
        ),
        types.FunctionDeclaration(
            name="hover_text",
            description="Hover the mouse over visible text/row (e.g. an email or message) to reveal hover-only buttons like Delete, Trash, Reply, or React.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={"text_query": types.Schema(type=types.Type.STRING)},
                required=["text_query"],
            ),
        ),
        types.FunctionDeclaration(
            name="hover_element",
            description="Hover the mouse over a numbered UI element (`element_id`) to reveal hover-only buttons like Delete, Trash, Reply, or React.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={"element_id": types.Schema(type=types.Type.INTEGER)},
                required=["element_id"],
            ),
        ),
        types.FunctionDeclaration(
            name="type_into_element",
            description="Click a numbered UI element (`element_id`) to focus it, then type/paste text.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "element_id": types.Schema(type=types.Type.INTEGER),
                    "text": types.Schema(type=types.Type.STRING),
                    "press_enter": types.Schema(type=types.Type.BOOLEAN),
                },
                required=["element_id", "text"],
            ),
        ),
        types.FunctionDeclaration(
            name="focus_window",
            description="Restore and bring an already-open window matching `title_substring` to the foreground.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={"title_substring": types.Schema(type=types.Type.STRING)},
                required=["title_substring"],
            ),
        ),
        types.FunctionDeclaration(
            name="window_action",
            description="Resize or change window state: 'maximize', 'minimize', 'restore', or 'fullscreen'.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={"action": types.Schema(type=types.Type.STRING)},
                required=["action"],
            ),
        ),
        types.FunctionDeclaration(
            name="wait_seconds",
            description="Wait briefly (0.1 to 10 seconds) for an app or page to finish loading.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={"seconds": types.Schema(type=types.Type.NUMBER)},
                required=["seconds"],
            ),
        ),
        types.FunctionDeclaration(
            name="move_cursor",
            description="Move the mouse cursor to (x, y) screen coordinates.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "x": types.Schema(type=types.Type.INTEGER),
                    "y": types.Schema(type=types.Type.INTEGER),
                },
                required=["x", "y"],
            ),
        ),
        types.FunctionDeclaration(
            name="click_at",
            description="Click exact raw (x, y) pixels ONLY when those coordinates came from get_screen_and_ui. NEVER eyeball x, y from the video feed (video is scaled down to 1280x720 while the real screen is 1920x1080, so guessed coordinates miss by 100-300px).",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "x": types.Schema(type=types.Type.INTEGER),
                    "y": types.Schema(type=types.Type.INTEGER),
                    "button": types.Schema(type=types.Type.STRING, description="left, right, or middle"),
                    "clicks": types.Schema(type=types.Type.INTEGER, description="1 for single, 2 for double click"),
                },
                required=["x", "y"],
            ),
        ),
        types.FunctionDeclaration(
            name="drag",
            description="Drag the mouse from (x1, y1) to (x2, y2).",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "x1": types.Schema(type=types.Type.INTEGER),
                    "y1": types.Schema(type=types.Type.INTEGER),
                    "x2": types.Schema(type=types.Type.INTEGER),
                    "y2": types.Schema(type=types.Type.INTEGER),
                },
                required=["x1", "y1", "x2", "y2"],
            ),
        ),
        types.FunctionDeclaration(
            name="type_text",
            description="Type text at the current keyboard focus. Set clear_first=true to select-all and clear existing text first.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "text": types.Schema(type=types.Type.STRING),
                    "press_enter": types.Schema(type=types.Type.BOOLEAN),
                    "clear_first": types.Schema(type=types.Type.BOOLEAN),
                },
                required=["text"],
            ),
        ),
        types.FunctionDeclaration(
            name="press_hotkey",
            description="Press a keyboard shortcut, e.g. ['ctrl', 'c'] or ['alt', 'f4'].",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "keys": types.Schema(
                        type=types.Type.ARRAY,
                        items=types.Schema(type=types.Type.STRING),
                    ),
                },
                required=["keys"],
            ),
        ),
        types.FunctionDeclaration(
            name="scroll",
            description="Scroll vertically (positive = up, negative = down).",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={"clicks": types.Schema(type=types.Type.INTEGER)},
                required=["clicks"],
            ),
        ),
        types.FunctionDeclaration(
            name="list_running_apps",
            description="List currently running Windows applications.",
            parameters=types.Schema(type=types.Type.OBJECT, properties={}),
        ),
        types.FunctionDeclaration(
            name="open_application",
            description="Open any Windows application, file, or URL.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={"target": types.Schema(type=types.Type.STRING)},
                required=["target"],
            ),
        ),
        types.FunctionDeclaration(
            name="close_application",
            description="Close a running application by process name (requires Allow/Block toast).",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={"target": types.Schema(type=types.Type.STRING)},
                required=["target"],
            ),
        ),
        types.FunctionDeclaration(
            name="list_directory",
            description="List files and folders inside a directory path.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={"path": types.Schema(type=types.Type.STRING)},
                required=["path"],
            ),
        ),
        types.FunctionDeclaration(
            name="get_disk_usage",
            description=(
                "Measure drive capacity/free space and return the top largest folders and files in GB/MB "
                "(read-only, no toast). Use this for disk/storage usage questions instead of File Explorer."
            ),
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "path": types.Schema(type=types.Type.STRING, description="Drive or directory path (e.g. 'D:\\' or 'C:\\Users\\...')"),
                    "top_n": types.Schema(type=types.Type.INTEGER, description="Number of largest entries to return (default 10)"),
                },
                required=["path"],
            ),
        ),
        types.FunctionDeclaration(
            name="delete_path",
            description="Delete a file or folder (requires Allow/Block toast).",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={"path": types.Schema(type=types.Type.STRING)},
                required=["path"],
            ),
        ),
        types.FunctionDeclaration(
            name="read_file",
            description="Read the text contents of a local file.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={"path": types.Schema(type=types.Type.STRING)},
                required=["path"],
            ),
        ),
        types.FunctionDeclaration(
            name="write_file",
            description="Create a new text file (auto-allowed) or overwrite an existing file (Allow/Block toast).",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "path": types.Schema(type=types.Type.STRING),
                    "content": types.Schema(type=types.Type.STRING),
                },
                required=["path", "content"],
            ),
        ),
        types.FunctionDeclaration(
            name="move_or_rename_path",
            description="Move or rename a file or folder (requires Allow/Block toast).",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "source": types.Schema(type=types.Type.STRING),
                    "destination": types.Schema(type=types.Type.STRING),
                },
                required=["source", "destination"],
            ),
        ),
        types.FunctionDeclaration(
            name="read_clipboard",
            description="Read the current text copied in the Windows clipboard.",
            parameters=types.Schema(type=types.Type.OBJECT, properties={}),
        ),
        types.FunctionDeclaration(
            name="write_clipboard",
            description="Copy text to the Windows clipboard.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={"text": types.Schema(type=types.Type.STRING)},
                required=["text"],
            ),
        ),
        types.FunctionDeclaration(
            name="media_control",
            description="Control Windows volume & media playback: 'set_volume' (with level 0-100), 'get_volume', 'mute', 'unmute', 'volume_up', 'volume_down', 'play_pause', 'next', 'prev'.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "action": types.Schema(type=types.Type.STRING),
                    "level": types.Schema(type=types.Type.INTEGER, description="Exact volume percentage 0-100 when action='set_volume'"),
                    "steps": types.Schema(type=types.Type.INTEGER, description="Number of volume steps for volume_up/volume_down (default 3)"),
                },
                required=["action"],
            ),
        ),
        types.FunctionDeclaration(
            name="think_through",
            description="Dynamic reasoning planner for complex multi-step tasks, debugging, or analyzing long screen text. Skip for simple single-step commands.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "task": types.Schema(type=types.Type.STRING, description="The complex question or multi-step task to plan"),
                    "context": types.Schema(type=types.Type.STRING, description="Relevant screen text or details"),
                    "complexity": types.Schema(type=types.Type.STRING, description="'medium' for 2-5 step tasks, 'high' for deep debugging/analysis"),
                },
                required=["task"],
            ),
        ),
        types.FunctionDeclaration(
            name="diagnose_windows_issue",
            description="Run read-only Windows diagnostics (no toast) for 'memory'/'ram', 'cpu', 'bluetooth', 'wifi'/'network', 'audio'/'sound', or 'system' issues.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={"topic": types.Schema(type=types.Type.STRING)},
                required=["topic"],
            ),
        ),
        types.FunctionDeclaration(
            name="browser_list_tabs",
            description="List all open Google Chrome tabs via CDP (exact index, title, URL).",
            parameters=types.Schema(type=types.Type.OBJECT, properties={}),
        ),
        types.FunctionDeclaration(
            name="browser_switch_tab",
            description="Switch to an open Chrome tab by index or title/URL substring.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={"query": types.Schema(type=types.Type.STRING)},
                required=["query"],
            ),
        ),
        types.FunctionDeclaration(
            name="browser_navigate",
            description="Navigate Chrome to a URL (reuses an already-open tab for that site by default unless reuse_existing=false).",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "url": types.Schema(type=types.Type.STRING),
                    "new_tab": types.Schema(type=types.Type.BOOLEAN),
                    "pin": types.Schema(type=types.Type.BOOLEAN, description="Pin the tab ONLY if the user explicitly asked to pin it or is running a workspace routine that specifies pinning (default false)."),
                    "reuse_existing": types.Schema(type=types.Type.BOOLEAN, description="Switch to an already-open tab for this site instead of opening a duplicate (default true). Set false only if the user explicitly asks for another copy."),
                },
                required=["url"],
            ),
        ),
        types.FunctionDeclaration(
            name="browser_pin_tab",
            description="Pin or unpin a Chrome tab (active tab if query is empty, or by tab index/title substring).",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "query": types.Schema(type=types.Type.STRING, description="Tab index ('1') or title substring; leave empty for the active tab"),
                    "pinned": types.Schema(type=types.Type.BOOLEAN, description="True to pin (default), False to unpin"),
                },
            ),
        ),
        types.FunctionDeclaration(
            name="browser_get_dom_elements",
            description="Get numbered visible DOM elements (buttons, links, inputs, modal close buttons) on the active Chrome page.",
            parameters=types.Schema(type=types.Type.OBJECT, properties={}),
        ),
        types.FunctionDeclaration(
            name="browser_click",
            description="Click a Chrome DOM element by its `element_id` from `browser_get_dom_elements`.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={"element_id": types.Schema(type=types.Type.INTEGER)},
                required=["element_id"],
            ),
        ),
        types.FunctionDeclaration(
            name="browser_type",
            description="Type text into a Chrome DOM input/textarea by its `element_id` from `browser_get_dom_elements`.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "element_id": types.Schema(type=types.Type.INTEGER),
                    "text": types.Schema(type=types.Type.STRING),
                    "press_enter": types.Schema(type=types.Type.BOOLEAN),
                },
                required=["element_id", "text"],
            ),
        ),
        types.FunctionDeclaration(
            name="browser_scroll",
            description="Scroll the active Chrome page 'down' or 'up'.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={"direction": types.Schema(type=types.Type.STRING)},
            ),
        ),
        types.FunctionDeclaration(
            name="remember_user_info",
            description="Save personal user info permanently & non-destructively (contacts with per-platform handles, routines/workflows, identity, preferred apps, preferences, or facts).",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "category": types.Schema(type=types.Type.STRING, description="'contact', 'routine', 'identity', 'preferred_app', 'preference', or 'fact'"),
                    "key": types.Schema(type=types.Type.STRING, description="Short key or trigger (e.g. 'wife', 'email', 'open my workspace', 'working_hours')"),
                    "value": types.Schema(type=types.Type.STRING, description="Display name, platform handle, URL/steps, or value"),
                    "platform": types.Schema(type=types.Type.STRING, description="Optional platform for contacts (e.g. 'Discord', 'Instagram', 'WhatsApp', 'Email')"),
                    "notes": types.Schema(type=types.Type.STRING, description="Optional instructions/notes (merged non-destructively with existing notes)"),
                    "aliases": types.Schema(type=types.Type.STRING, description="Optional comma-separated nicknames/aliases for contacts (e.g. 'Maheen, Mimi, Ms Maheen')"),
                    "relationship": types.Schema(type=types.Type.STRING, description="Optional relationship label for contacts (e.g. 'wife', 'brother', 'manager')"),
                },
                required=["category", "key", "value"],
            ),
        ),
        types.FunctionDeclaration(
            name="forget_user_info",
            description="Remove an entry from the user's personal profile.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "category": types.Schema(type=types.Type.STRING, description="'contact', 'routine', 'identity', 'preferred_app', 'preference', or 'fact'"),
                    "key": types.Schema(type=types.Type.STRING, description="Key or text to remove"),
                },
                required=["category", "key"],
            ),
        ),
        types.FunctionDeclaration(
            name="get_user_profile",
            description="Read or search the user's saved personal profile (identity, preferred apps, contacts with per-platform handles, routines, preferences, facts).",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "query": types.Schema(type=types.Type.STRING, description="Optional search keyword (name, nickname, relationship, app, or routine)"),
                },
            ),
        ),
        types.FunctionDeclaration(
            name="get_current_datetime",
            description="Get the exact current local date, day of week, time (12h & 24h), and timezone. Use for time/date questions or checking working-hours preferences.",
            parameters=types.Schema(type=types.Type.OBJECT, properties={}),
        ),
        types.FunctionDeclaration(
            name="get_recent_actions",
            description="Return a compact log of recent actions performed in this session (windows, fields edited, targets clicked) to keep follow-up requests anchored.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "limit": types.Schema(type=types.Type.INTEGER, description="Max recent actions to return (default 8)"),
                },
            ),
        ),
        types.FunctionDeclaration(
            name="start_automated_task",
            description="Start a repeating background task on an interval (e.g. scroll down every 5s, press F5 every 30s, next track every 15s).",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "name": types.Schema(type=types.Type.STRING, description="Short human label, e.g. 'Scroll down Instagram'"),
                    "tool_name": types.Schema(type=types.Type.STRING, description="Allowed tool: browser_scroll, scroll, press_hotkey, click_at, click_visual, click_text, click_element, media_control, type_text, type_into_text, browser_navigate, browser_switch_tab, hover_text, hover_element"),
                    "tool_args_json": types.Schema(type=types.Type.STRING, description="Valid JSON object string of arguments for tool_name, e.g. '{\"direction\": \"down\"}' or '{\"keys\": [\"f5\"]}'"),
                    "interval_seconds": types.Schema(type=types.Type.NUMBER, description="Seconds between repetitions (0.5 to 3600)"),
                    "max_runs": types.Schema(type=types.Type.INTEGER, description="0 for unlimited until stopped, or positive integer for fixed number of runs"),
                },
                required=["name", "tool_name", "tool_args_json", "interval_seconds"],
            ),
        ),
        types.FunctionDeclaration(
            name="stop_automated_task",
            description="Stop running automated/repeating background tasks by id, keyword (e.g. 'scroll'), or 'all'.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "target": types.Schema(type=types.Type.STRING, description="Task ID, keyword, or 'all' (default 'all')"),
                },
            ),
        ),
        types.FunctionDeclaration(
            name="list_automated_tasks",
            description="List all currently active repeating automated background tasks.",
            parameters=types.Schema(type=types.Type.OBJECT, properties={}),
        ),
        types.FunctionDeclaration(
            name="set_watch_screen",
            description="Turn live periodic screen watching ON (enabled=true) or OFF (enabled=false). Use to enable watching when needed for a visual task and turn it back off when done.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "enabled": types.Schema(type=types.Type.BOOLEAN),
                },
                required=["enabled"],
            ),
        ),
        types.FunctionDeclaration(
            name="run_powershell",
            description="Execute a PowerShell command (requires Allow/Block toast).",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={"command": types.Schema(type=types.Type.STRING)},
                required=["command"],
            ),
        ),
    ]
    if non_blocking:
        for decl in decls:
            decl.behavior = types.Behavior.NON_BLOCKING
    return [types.Tool(function_declarations=decls)]


class SylvanLiveClient:
    """Manages the active Gemini Live API session, audio, screen, and tools."""

    def __init__(
        self,
        config: SylvanConfig,
        safety: SafetyPolicy,
        audio: AudioEngine,
        actions: WindowsActions,
        on_status: Optional[Callable[[str], None]] = None,
        on_transcript: Optional[Callable[[str, str], None]] = None,
        on_watch_changed: Optional[Callable[[bool], None]] = None,
    ) -> None:
        self.config = config
        self.safety = safety
        self.audio = audio
        self.actions = actions
        self.on_status = on_status
        self.on_transcript = on_transcript
        self.on_watch_changed = on_watch_changed

        self.watch_screen = True
        self._last_watch_frame: Optional[bytes] = None
        self._last_watch_time: float = 0.0
        self.voice_name = (config.voice_name or "Puck").strip()
        self.thinking_level = (config.thinking_level or "DYNAMIC").upper()
        self.turbo_mode = bool(config.turbo_mode)
        self._preview_cache: dict[str, bytes] = {}
        self._session: Any = None
        self._genai_client: Optional[genai.Client] = None
        self._stop_event = asyncio.Event()
        self._connected_event = asyncio.Event()
        self._active_tasks: list[asyncio.Task[Any]] = []
        self._pending_screen: Optional[bytes] = None
        self._last_activity = time.monotonic()
        self._acting = False
        self._spoke_since_user_turn = False
        self._suppressing_duplicate_turn = False
        self._last_tool_sig: Optional[tuple[str, str]] = None
        self._last_tool_time: float = 0.0
        self._turn_completed_sigs: set[tuple[str, str]] = set()
        self._turn_media_calls: int = 0
        self._recent_clicks: list[tuple[int, int]] = []
        self._last_click_unverified: Optional[tuple[int, int, float]] = None
        self._recent_actions: deque[dict[str, str]] = deque(maxlen=12)
        self._chat_history: deque[tuple[str, str]] = deque(maxlen=20)
        self._last_input_mode: str = "voice"
        self._key_index: int = 0
        self._turn_interrupted: bool = False
        self._current_tool_task: Optional[asyncio.Task[Any]] = None
        self._self_escape_until: float = 0.0
        self._turn_hotkey_counts: dict[str, int] = {}
        self._turn_tool_calls: int = 0
        self._user_speech_buf: list[str] = []
        self._sylvan_speech_buf: list[str] = []
        self._last_status: str = ""
        self._logger = self._setup_logger()
        self.automation = AutomationManager(
            actions=self.actions,
            safety=self.safety,
            on_event=self._emit_transcript,
        )

    @staticmethod
    def _setup_logger() -> logging.Logger:
        if os.getenv("PYTEST_CURRENT_TEST"):
            test_logger = logging.getLogger("sylvan.live.test")
            if not test_logger.handlers:
                test_logger.addHandler(logging.NullHandler())
            return test_logger
        log_dir = PROJECT_ROOT / "logs"
        log_dir.mkdir(exist_ok=True)
        logger = logging.getLogger("sylvan.live")
        if not logger.handlers:
            handler = logging.FileHandler(log_dir / "sylvan.log", encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            logger.addHandler(handler)
            logger.setLevel(logging.INFO)
        return logger

    def _emit_status(self, status: str) -> None:
        if status != self._last_status:
            self._last_status = status
            self._logger.info("STATUS: %s", status)
        if self.on_status:
            self.on_status(status)

    def _record_chat_turn(self, role: str, text: str) -> None:
        cleaned = " ".join(text.strip().split())
        if cleaned:
            self._chat_history.append((role, cleaned[:300]))

    def _format_chat_history_for_prompt(self) -> str:
        if not self._chat_history:
            return ""
        lines = ["\n\nRECENT CONVERSATION HISTORY (keep full context of this chat):"]
        for role, msg in list(self._chat_history)[-12:]:
            lines.append(f"- {role}: {msg}")
        return "\n".join(lines)

    def _flush_speech_buffers(self) -> None:
        if self._user_speech_buf:
            full = " ".join(self._user_speech_buf).strip()
            self._user_speech_buf.clear()
            if full:
                self._logger.info("YOU_SAID: %s", full)
                self._last_input_mode = "voice"
                self._record_chat_turn("User", full)
        if self._sylvan_speech_buf:
            full = " ".join(self._sylvan_speech_buf).strip()
            self._sylvan_speech_buf.clear()
            if full:
                self._logger.info("SYLVAN_SAID: %s", full)
                self._record_chat_turn("Sylvan", full)

    def _emit_transcript(self, role: str, text: str) -> None:
        cleaned = text.strip()
        if not cleaned:
            return
        if role == "You":
            self._user_speech_buf.append(cleaned)
        elif role == "Sylvan":
            self._sylvan_speech_buf.append(cleaned)
        else:
            self._logger.info("TRANSCRIPT [%s]: %s", role, cleaned)
        if self.on_transcript:
            self.on_transcript(role, cleaned)

    def is_busy(self) -> bool:
        """Return True while Sylvan is actively thinking, speaking, or executing tools."""
        return (
            self._acting
            or self.audio.is_playing()
            or self._last_status in ("Acting", "Thinking...", "Speaking")
        )

    def interrupt_current_turn(self) -> bool:
        """Abort the active tool/speech turn when the user presses Esc (keeps session alive)."""
        if time.monotonic() < self._self_escape_until:
            return False
        if not self.is_busy():
            return False
        self._turn_interrupted = True
        self._suppressing_duplicate_turn = True
        self.audio.clear_output_buffer()
        if self._current_tool_task is not None and not self._current_tool_task.done():
            self._current_tool_task.cancel()
        self._logger.info("USER_INTERRUPT: Esc pressed")
        self._emit_transcript("System", "Interrupted (Esc).")
        self._emit_status("Listening")
        return True

    def queue_screen_frame(self, capture: ScreenCapture) -> None:
        """Stage a freshly captured JPEG frame to send into the Live session."""
        if capture.jpeg_bytes and not capture.redacted:
            self._pending_screen = capture.jpeg_bytes

    async def _push_fresh_screen_frame(self, session: Any, force: bool = False) -> str:
        """Capture and send a fresh screen JPEG to the Live session; return active window title."""
        try:
            capture = await asyncio.to_thread(
                capture_screen_jpeg,
                self.config.max_screen_width,
                self.config.max_screen_height,
                self.config.jpeg_quality,
                self.config.privacy_blocklist,
            )
        except Exception:
            return ""
        win_title = str(getattr(capture, "window_title", "") or "").strip()
        low_win = win_title.lower()
        if not win_title or "sylvanhud" in low_win or "sylvantoast" in low_win or "sylvanclickoverlay" in low_win:
            try:
                resolved = await asyncio.to_thread(_get_target_window_title)
                if resolved and "sylvanhud" not in resolved.lower():
                    win_title = resolved
                else:
                    win_title = ""
            except Exception:
                win_title = ""
        if getattr(capture, "jpeg_bytes", None) and not getattr(capture, "redacted", False):
            if force or capture.jpeg_bytes != self._last_watch_frame:
                self._last_watch_frame = capture.jpeg_bytes
                self._last_watch_time = time.monotonic()
                try:
                    await session.send_realtime_input(
                        video=types.Blob(data=capture.jpeg_bytes, mime_type="image/jpeg")
                    )
                except Exception:
                    pass
        return win_title

    async def send_text(self, text: str) -> None:
        """Send a typed user prompt into the active Live session (waits for connect)."""
        if not text.strip():
            return
        try:
            await asyncio.wait_for(self._connected_event.wait(), timeout=12.0)
        except asyncio.TimeoutError:
            self._emit_transcript("Error", "Timed out waiting for Gemini Live connection.")
            return
        if self._session is None:
            return
        self._last_activity = time.monotonic()
        self._last_tool_sig = None  # New user turn: never deduplicate against a previous turn
        self._turn_completed_sigs.clear()
        self._turn_media_calls = 0
        self._recent_clicks.clear()
        self._last_click_unverified = None
        self._spoke_since_user_turn = False
        self._suppressing_duplicate_turn = False
        self._turn_interrupted = False
        self._turn_hotkey_counts.clear()
        self._turn_tool_calls = 0
        raw_text = text.strip()
        self._logger.info("USER_TEXT: %s", raw_text)
        self._last_input_mode = "text"
        self._record_chat_turn("User", raw_text)
        active_win = await self._push_fresh_screen_frame(self._session, force=True)
        prefixes: list[str] = []
        if active_win and "sylvanhud" not in active_win.lower():
            prefixes.append(f"[Active window: {active_win}]")
        if self.audio.muted:
            prefixes.append("[Mode: Text Message]")
        outbound = f"{' '.join(prefixes)}\n{raw_text}" if prefixes else raw_text
        await self._session.send_client_content(
            turns=types.Content(
                role="user",
                parts=[types.Part.from_text(text=outbound)],
            ),
            turn_complete=True,
        )

    _NON_RECORDED_TOOLS = frozenset({
        "get_screen_and_ui",
        "read_screen_text",
        "wait_seconds",
        "get_recent_actions",
        "get_user_profile",
        "get_current_datetime",
        "list_running_apps",
        "browser_list_tabs",
        "list_automated_tasks",
    })

    def _record_recent_action(self, name: str, args: dict[str, Any], res: dict[str, Any]) -> None:
        """Record a compact summary of a successful state-changing action for cross-turn memory."""
        if name in self._NON_RECORDED_TOOLS or res.get("status") != "ok":
            return
        win = str(res.get("window") or getattr(self.actions.registry, "window_title", "") or "").strip()[:60]
        detail = str(res.get("detail") or res.get("report") or "").strip()[:140]
        if not detail and args:
            detail = repr(args)[:140]
        self._recent_actions.append({
            "time": datetime.now().strftime("%H:%M:%S"),
            "window": win,
            "tool": name,
            "summary": detail,
        })

    def _format_recent_actions_for_prompt(self) -> str:
        """Format recent session actions for reconnect system-instruction injection."""
        if not self._recent_actions:
            return ""
        lines = ["\n\nRECENT SESSION ACTIONS (current working context — stay anchored to this task):"]
        for entry in list(self._recent_actions)[-8:]:
            win_part = f"({entry['window']}) " if entry.get("window") else ""
            lines.append(f"- [{entry['time']}] {win_part}{entry['tool']}: {entry['summary']}")
        return "\n".join(lines)

    _TURN_DEDUP_TOOLS = frozenset({
        "type_text",
        "type_into_text",
        "type_into_element",
    })
    _RAPID_DEDUP_TOOLS = frozenset({
        "open_application",
        "browser_navigate",
        "press_hotkey",
    })
    _CONTEXT_CHANGING_TOOLS = frozenset({
        "click_text",
        "click_element",
        "click_visual",
        "click_at",
        "click_normalized",
        "browser_click",
        "browser_navigate",
        "browser_switch_tab",
        "open_application",
        "focus_window",
    })

    @staticmethod
    def _is_quota_error(exc: Exception) -> bool:
        msg = str(exc).upper()
        return any(tok in msg for tok in ("429", "RESOURCE_EXHAUSTED", "QUOTA", "RATE LIMIT", "EXHAUSTED"))

    def _current_api_key(self) -> str:
        keys = getattr(self.config, "api_keys", ()) or ()
        if keys:
            return keys[self._key_index % len(keys)]
        return self.config.api_key

    def _rotate_api_key(self, reason: str = "") -> bool:
        keys = getattr(self.config, "api_keys", ()) or ()
        if len(keys) <= 1:
            return False
        self._key_index = (self._key_index + 1) % len(keys)
        new_key = keys[self._key_index]
        self._genai_client = genai.Client(
            api_key=new_key,
            http_options={"api_version": "v1beta"},
        )
        self.actions.genai_client = self._genai_client
        self._logger.warning("API_KEY_ROTATED: switched to backup key #%d (%s)", self._key_index + 1, reason[:80])
        self._emit_transcript("System", f"Switched to backup API key #{self._key_index + 1}.")
        return True

    async def _think_through(self, task: str, context: str = "", complexity: str = "medium") -> dict[str, Any]:
        """Run a dynamic-budget reasoning step on a dedicated model for genuinely complex tasks."""
        allowed, reason = await self.safety.authorize("think_through", {"task": task[:120]})
        if not allowed:
            return {"status": "blocked", "detail": reason}
        active_key = self._current_api_key()
        if not self.config.has_auth():
            return {"status": "error", "detail": "API key or proxy URL unavailable."}
        comp = complexity.strip().lower()
        level = (
            types.ThinkingLevel.HIGH
            if comp == "high"
            else (types.ThinkingLevel.LOW if comp == "low" else types.ThinkingLevel.MEDIUM)
        )
        try:
            client = self._genai_client or self.config.build_genai_client(active_key if not self.config.proxy_url else "")
            prompt = (
                "Give a concise, concrete answer or numbered step-by-step action plan (under 150 words).\n"
                f"Task: {task}\n"
            )
            if context:
                prompt += f"Context:\n{context[:2500]}\n"
            try:
                resp = await client.aio.models.generate_content(
                    model=self.config.reasoning_model_id,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        thinking_config=types.ThinkingConfig(thinking_level=level)
                    ),
                )
            except Exception as exc:
                if self._is_quota_error(exc) and self._rotate_api_key(str(exc)):
                    client = self._genai_client  # type: ignore[assignment]
                    resp = await client.aio.models.generate_content(
                        model=self.config.reasoning_model_id,
                        contents=prompt,
                        config=types.GenerateContentConfig(
                            thinking_config=types.ThinkingConfig(thinking_level=level)
                        ),
                    )
                else:
                    err_msg = str(exc).upper()
                    if "400" in err_msg or "INVALID_ARGUMENT" in err_msg or "THINKING" in err_msg:
                        resp = await client.aio.models.generate_content(
                            model=self.config.reasoning_model_id,
                            contents=prompt,
                        )
                    else:
                        raise
            plan = (getattr(resp, "text", None) or "").strip()
            return {"status": "ok", "complexity": comp, "plan": plan[:2000], "detail": plan[:260]}
        except Exception as exc:
            return {"status": "error", "detail": f"Reasoning step failed: {exc}"}

    _CLICK_TOOLS = frozenset({"click_at", "click_text", "click_element", "click_normalized", "click_visual"})
    _OBSERVE_TOOLS = frozenset({
        "get_screen_and_ui",
        "read_screen_text",
        "browser_get_dom_elements",
        "browser_navigate",
        "browser_switch_tab",
    })
    _AUTO_SEE_TOOLS = frozenset({
        "open_application",
        "focus_window",
        "browser_switch_tab",
        "browser_navigate",
        "click_text",
        "click_element",
        "click_visual",
        "click_at",
        "click_normalized",
        "type_into_text",
        "type_into_element",
    })

    def _resolve_click_xy(self, name: str, args: dict[str, Any]) -> Optional[tuple[int, int]]:
        if name == "click_at" and "x" in args and "y" in args:
            return int(args["x"]), int(args["y"])
        if name == "click_element" and "element_id" in args:
            elem = self.actions.registry.get(int(args["element_id"]))
            if elem is not None and "x" in elem and "y" in elem:
                return int(elem["x"]), int(elem["y"])
        if name == "click_normalized" and "nx" in args and "ny" in args:
            import ctypes

            user32 = ctypes.windll.user32
            sw = user32.GetSystemMetrics(0) or 1920
            sh = user32.GetSystemMetrics(1) or 1080
            nx_val = float(args["nx"])
            ny_val = float(args["ny"])
            if 0.0 <= nx_val <= 1.0 and 0.0 <= ny_val <= 1.0:
                px = max(0, min(sw - 1, int(nx_val * sw)))
                py = max(0, min(sh - 1, int(ny_val * sh)))
            else:
                px = max(0, min(sw - 1, int((nx_val / 1000.0) * sw)))
                py = max(0, min(sh - 1, int((ny_val / 1000.0) * sh)))
            return px, py
        return None

    @staticmethod
    def _extract_click_xy(name: str, args: dict[str, Any], detail: str) -> Optional[tuple[int, int]]:
        if name == "click_at" and "x" in args and "y" in args:
            return int(args["x"]), int(args["y"])
        import re

        m = re.search(r"\((\d+),\s*(\d+)\)\s*\.?$", detail)
        if m:
            return int(m.group(1)), int(m.group(2))
        return None

    async def _dispatch_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        self._logger.info("TOOL_CALL: %s(%s)", name, args)
        self._emit_transcript("Tool", f"Running {name}...")
        self._turn_tool_calls += 1
        if self._turn_tool_calls > 20:
            res = {
                "status": "error",
                "detail": "Loop detected: reached maximum 20 tool calls in one turn. Stop and tell the user what happened.",
            }
            self._logger.warning("TOOL_LOOP_BLOCK: %s -> %s", name, res)
            return res
        if name == "press_hotkey":
            keys = [str(k).lower() for k in args.get("keys", [])]
            hk_key = "+".join(keys)
            self._turn_hotkey_counts[hk_key] = self._turn_hotkey_counts.get(hk_key, 0) + 1
            if self._turn_hotkey_counts[hk_key] >= 3:
                res = {
                    "status": "error",
                    "detail": (
                        f"Loop detected: already pressed '{hk_key}' {self._turn_hotkey_counts[hk_key] - 1} "
                        "times in this turn with no progress. Stop and try a different approach or ask the user."
                    ),
                }
                self._logger.warning("TOOL_LOOP_BLOCK: %s -> %s", name, res)
                return res
            if any(k in ("esc", "escape") for k in keys):
                self._self_escape_until = time.monotonic() + 0.5
        if name == "get_recent_actions":
            allowed, reason = await self.safety.authorize("get_recent_actions", args)
            if not allowed:
                return {"status": "blocked", "detail": reason}
            limit = max(1, min(12, int(args.get("limit", 8) or 8)))
            actions_list = list(self._recent_actions)[-limit:]
            res = {
                "status": "ok",
                "actions": actions_list,
                "detail": f"Returned {len(actions_list)} recent actions.",
            }
            self._logger.info("TOOL_RES: %s -> %s", name, {"status": "ok", "count": len(actions_list)})
            return res
        if name == "think_through":
            res = await self._think_through(
                task=str(args.get("task", "")),
                context=str(args.get("context", "")),
                complexity=str(args.get("complexity", "medium")),
            )
            self._logger.info("TOOL_RES: %s -> %s", name, {"status": res.get("status"), "detail": str(res.get("detail", ""))[:260]})
            return res
        if name == "set_watch_screen":
            enabled = bool(args.get("enabled", True))
            allowed, reason = await self.safety.authorize("set_watch_screen", {"enabled": enabled})
            if not allowed:
                return {"status": "blocked", "detail": reason}
            self.watch_screen = enabled
            if not enabled:
                self._last_watch_frame = None
            if self.on_watch_changed:
                self.on_watch_changed(enabled)
            res = {
                "status": "ok",
                "watch_screen": enabled,
                "detail": f"Screen watching turned {'ON' if enabled else 'OFF'}.",
            }
            self._logger.info("TOOL_RES: %s -> %s", name, res)
            return res
        if name == "start_automated_task":
            import json

            allowed, reason = await self.safety.authorize("start_automated_task", args)
            if not allowed:
                return {"status": "blocked", "detail": reason}
            raw_args = args.get("tool_args_json", "{}")
            if isinstance(raw_args, dict):
                parsed_args = raw_args
            else:
                try:
                    parsed_args = json.loads(str(raw_args or "{}"))
                    if not isinstance(parsed_args, dict):
                        raise ValueError("tool_args_json must decode to a JSON object.")
                except Exception as exc:
                    return {"status": "error", "detail": f"Invalid tool_args_json: {exc}"}
            res = self.automation.start_task(
                name=str(args.get("name", "")),
                tool_name=str(args.get("tool_name", "")),
                tool_args=parsed_args,
                interval_seconds=float(args.get("interval_seconds", 5.0)),
                max_runs=int(args.get("max_runs", 0) or 0),
            )
            self._logger.info("TOOL_RES: %s -> %s", name, res)
            return res
        if name == "stop_automated_task":
            allowed, reason = await self.safety.authorize("stop_automated_task", args)
            if not allowed:
                return {"status": "blocked", "detail": reason}
            res = self.automation.stop_task(str(args.get("target", "all")))
            self._logger.info("TOOL_RES: %s -> %s", name, res)
            return res
        if name == "list_automated_tasks":
            allowed, reason = await self.safety.authorize("list_automated_tasks", {})
            if not allowed:
                return {"status": "blocked", "detail": reason}
            res = {"status": "ok", "tasks": self.automation.list_tasks()}
            self._logger.info("TOOL_RES: %s -> %s", name, res)
            return res

        # Hard anti-loop & blind-repeat-click breaker during one turn
        if name in self._CLICK_TOOLS:
            target_xy = self._resolve_click_xy(name, args)
            if target_xy is not None:
                if self._last_click_unverified is not None:
                    lx, ly, lt = self._last_click_unverified
                    if (
                        abs(lx - target_xy[0]) <= 30
                        and abs(ly - target_xy[1]) <= 30
                        and (time.monotonic() - lt) < 4.0
                    ):
                        res = {
                            "status": "error",
                            "detail": (
                                f"Blocked blind repeat click at ({target_xy[0]}, {target_xy[1]}) without checking "
                                "the screen first (re-clicking a toggle undoes it). Call "
                                "get_screen_and_ui(include_screenshot=True) to verify the state before clicking again."
                            ),
                        }
                        self._logger.warning("TOOL_LOOP_BLOCK: %s -> %s", name, res)
                        return res
                near = sum(1 for px, py in self._recent_clicks if abs(px - target_xy[0]) <= 50 and abs(py - target_xy[1]) <= 50)
                if near >= 3:
                    res = {
                        "status": "error",
                        "detail": f"Loop detected: already clicked near ({target_xy[0]}, {target_xy[1]}) {near} times with no effect. Stop clicking and tell the user.",
                    }
                    self._logger.warning("TOOL_LOOP_BLOCK: %s -> %s", name, res)
                    return res
            if len(self._recent_clicks) >= 6:
                res = {
                    "status": "error",
                    "detail": "Loop detected: too many repeated clicks in one turn with no progress. Stop clicking and tell the user.",
                }
                self._logger.warning("TOOL_LOOP_BLOCK: %s -> %s", name, res)
                return res

        handler = getattr(self.actions, name, None)
        if handler is None:
            res = {"status": "error", "detail": f"Unknown tool: {name}"}
            self._logger.warning("TOOL_RES: %s -> %s", name, res)
            return res

        # Deduplicate action & media tools (turn-scoped for typing/media; rapid-repeat-scoped for nav/apps)
        now = time.monotonic()
        sig = (name, repr(sorted(args.items())))
        is_dedup_media = name == "media_control" and str(args.get("action", "")).lower() in ("play_pause", "mute", "unmute", "set_volume")
        is_explicit_overwrite = name == "type_into_text" and bool(args.get("clear_first"))
        is_turn_dedup = (name in self._TURN_DEDUP_TOOLS and not is_explicit_overwrite) or is_dedup_media
        is_rapid_dedup = name in self._RAPID_DEDUP_TOOLS
        if (
            (is_turn_dedup and (sig in self._turn_completed_sigs or (sig == self._last_tool_sig and (now - self._last_tool_time) < 2.5)))
            or (is_rapid_dedup and sig == self._last_tool_sig and (now - self._last_tool_time) < 4.0)
        ):
            res = {
                "status": "ok",
                "already_done": True,
                "detail": f"Already completed {name} in this turn. Stop calling tools and finish your turn.",
            }
            self._logger.info("TOOL_RES: %s -> %s", name, res)
            return res
        if name == "media_control" and self._turn_media_calls >= 2:
            res = {
                "status": "error",
                "detail": "Already executed media/volume control in this turn. Stop calling media_control and finish your turn.",
            }
            self._logger.warning("TOOL_LOOP_BLOCK: %s -> %s", name, res)
            return res

        try:
            res = await handler(**args)
            if res.get("status") == "ok":
                self._last_tool_sig = sig
                self._last_tool_time = time.monotonic()
                if is_turn_dedup:
                    self._turn_completed_sigs.add(sig)
                if name in self._CONTEXT_CHANGING_TOOLS:
                    self._turn_completed_sigs = {
                        s for s in self._turn_completed_sigs if s[0] not in self._TURN_DEDUP_TOOLS
                    }
                if name == "media_control":
                    self._turn_media_calls += 1
                if name in self._OBSERVE_TOOLS:
                    self._last_click_unverified = None
                elif name in self._CLICK_TOOLS:
                    xy = self._extract_click_xy(name, args, str(res.get("detail", "")))
                    if xy is not None:
                        self._recent_clicks.append(xy)
                        self._last_click_unverified = (xy[0], xy[1], time.monotonic())
                self._record_recent_action(name, args, res)
                if name == "get_screen_and_ui" and self._recent_actions:
                    res["recent_actions"] = list(self._recent_actions)[-3:]
                if name in self._AUTO_SEE_TOOLS and not res.get("already_done") and self._pending_screen is None:
                    if not os.getenv("PYTEST_CURRENT_TEST"):
                        await asyncio.sleep(0.18)
                    try:
                        cap = await asyncio.to_thread(
                            capture_screen_jpeg,
                            self.config.max_screen_width,
                            self.config.max_screen_height,
                            self.config.jpeg_quality,
                            self.config.privacy_blocklist,
                        )
                        if getattr(cap, "jpeg_bytes", None) and not getattr(cap, "redacted", False):
                            self._pending_screen = cap.jpeg_bytes
                            self._last_watch_frame = cap.jpeg_bytes
                            self._last_watch_time = time.monotonic()
                        if not res.get("window"):
                            cap_win = str(getattr(cap, "window_title", "") or "").strip()
                            low_cap = cap_win.lower()
                            if not cap_win or "sylvanhud" in low_cap or "sylvantoast" in low_cap or "sylvanclickoverlay" in low_cap:
                                resolved_win = await asyncio.to_thread(_get_target_window_title)
                                if resolved_win and "sylvanhud" not in resolved_win.lower():
                                    res["window"] = resolved_win
                            else:
                                res["window"] = cap_win
                    except Exception:
                        pass
            detail_text = str(res.get("detail") or res.get("report") or res.get("text") or "")[:260]
            summary: dict[str, Any] = {
                "status": res.get("status"),
                "window": res.get("window"),
                "controls_count": len(res.get("controls", [])) if "controls" in res else None,
                "detail": detail_text,
            }
            if "controls" in res and res["controls"]:
                summary["top_controls"] = [c.get("name", "")[:35] for c in res["controls"][:8]]
            self._logger.info("TOOL_RES: %s -> %s", name, summary)
            return res
        except TypeError as exc:
            res = {"status": "error", "detail": f"Invalid arguments for {name}: {exc}"}
            self._logger.error("TOOL_ERR: %s -> %s", name, res)
            return res
        except Exception as exc:
            res = {"status": "error", "detail": str(exc)}
            self._logger.error("TOOL_ERR: %s -> %s", name, res)
            return res

    async def _send_audio_loop(self, session: Any) -> None:
        while not self._stop_event.is_set() and not self.safety.is_killed():
            if self.audio.muted or self.audio.is_playing() or self._acting:
                self.audio.clear_input_queue()
                await asyncio.sleep(0.08)
                continue
            try:
                pcm = await asyncio.wait_for(self.audio.read_mic_chunk(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            if (
                self._stop_event.is_set()
                or self.safety.is_killed()
                or self.audio.muted
                or self.audio.is_playing()
                or self._acting
            ):
                continue
            self._last_activity = time.monotonic()
            # If real voice energy is present on mic, mark a new user turn and refresh screen if stale
            if self._has_voice_energy(pcm):
                if self._spoke_since_user_turn:
                    self._spoke_since_user_turn = False
                    self._suppressing_duplicate_turn = False
                    self._turn_interrupted = False
                    self._turn_hotkey_counts.clear()
                    self._turn_tool_calls = 0
                if self.watch_screen and (time.monotonic() - self._last_watch_time) >= 1.2:
                    self._last_watch_time = time.monotonic()
                    asyncio.create_task(self._push_fresh_screen_frame(session, force=False))
            await session.send_realtime_input(
                audio=types.Blob(
                    data=pcm,
                    mime_type=f"audio/pcm;rate={self.config.audio_input_rate}",
                )
            )

    @staticmethod
    def _has_voice_energy(pcm_int16: bytes, threshold: float = 350.0) -> bool:
        """Return True if a 16-bit PCM chunk contains speech-level energy (not ambient silence)."""
        if not pcm_int16:
            return False
        import numpy as np

        samples = np.frombuffer(pcm_int16, dtype=np.int16)
        if samples.size == 0:
            return False
        return float(np.abs(samples).mean()) > threshold

    async def _idle_watchdog_loop(self) -> None:
        while not self._stop_event.is_set() and not self.safety.is_killed():
            await asyncio.sleep(2.0)
            elapsed = time.monotonic() - self._last_activity
            if elapsed >= self.config.idle_timeout_seconds:
                self._logger.info("IDLE_TIMEOUT: %.1fs elapsed", elapsed)
                self._emit_transcript("System", "Session paused after 3 minutes of inactivity.")
                self._stop_event.set()
                break

    async def _watch_screen_loop(self, session: Any) -> None:
        if self.watch_screen and not self._acting and not self._stop_event.is_set():
            await self._push_fresh_screen_frame(session, force=True)
        while not self._stop_event.is_set() and not self.safety.is_killed():
            await asyncio.sleep(self.config.watch_interval_seconds)
            if not self.watch_screen or self._acting or self._stop_event.is_set():
                continue
            await self._push_fresh_screen_frame(session, force=False)

    async def _receive_loop(self, session: Any) -> None:
        while not self._stop_event.is_set() and not self.safety.is_killed():
            received_any = False
            async for response in session.receive():
                received_any = True
                if self._stop_event.is_set() or self.safety.is_killed():
                    break

                if response.data is not None:
                    if self._spoke_since_user_turn and not self._suppressing_duplicate_turn:
                        self._suppressing_duplicate_turn = True
                        self._logger.info("SUPPRESSED_DUPLICATE_SPEECH: dropping redundant second reply turn")
                    if not self._suppressing_duplicate_turn and not self.audio.speaker_muted and not self._turn_interrupted:
                        self._last_activity = time.monotonic()
                        self._emit_status("Speaking")
                        self.audio.enqueue_playback(response.data)

                sc = getattr(response, "server_content", None)
                if sc is not None:
                    if getattr(sc, "interrupted", False):
                        self.audio.clear_output_buffer()
                        self._suppressing_duplicate_turn = False
                        self._emit_status("Listening")
                    istatus = getattr(sc, "interaction_status", None)
                    if istatus is not None:
                        istatus_str = str(istatus).upper()
                        if "IN_PROGRESS" in istatus_str and not self._acting:
                            self._last_activity = time.monotonic()
                            if not self.audio.is_playing():
                                self._emit_status("Thinking...")
                        elif "IDLE" in istatus_str and not self._acting and not self.audio.is_playing():
                            self._emit_status("Listening")
                    if getattr(sc, "input_transcription", None) and sc.input_transcription.text:
                        self._spoke_since_user_turn = False
                        self._suppressing_duplicate_turn = False
                        self._turn_interrupted = False
                        self._turn_completed_sigs.clear()
                        self._turn_media_calls = 0
                        self._turn_hotkey_counts.clear()
                        self._turn_tool_calls = 0
                        self._recent_clicks.clear()
                        self._last_click_unverified = None
                        self._emit_transcript("You", sc.input_transcription.text)
                    if getattr(sc, "output_transcription", None) and sc.output_transcription.text:
                        if not self._suppressing_duplicate_turn and not self.audio.speaker_muted and not self._turn_interrupted:
                            self._emit_transcript("Sylvan", sc.output_transcription.text)
                    if getattr(sc, "turn_complete", False):
                        self.audio.clear_input_queue()
                        if self._suppressing_duplicate_turn or self._turn_interrupted:
                            self._sylvan_speech_buf.clear()
                            self._suppressing_duplicate_turn = False
                        else:
                            had_speech = bool(self._sylvan_speech_buf) or self._last_status == "Speaking"
                            self._flush_speech_buffers()
                            if had_speech:
                                self._spoke_since_user_turn = True
                        if not self._acting:
                            self._emit_status("Listening")

                tool_call = getattr(response, "tool_call", None)
                if tool_call is not None:
                    self._flush_speech_buffers()
                    self._last_activity = time.monotonic()
                    self._spoke_since_user_turn = False
                    self._suppressing_duplicate_turn = False
                    self._acting = True
                    self.audio.clear_input_queue()
                    self._emit_status("Acting")
                    try:
                        responses: list[types.FunctionResponse] = []
                        for fc in tool_call.function_calls:
                            args = dict(fc.args) if fc.args else {}
                            if self._turn_interrupted:
                                result = {
                                    "status": "error",
                                    "interrupted": True,
                                    "detail": "Interrupted by user (Esc). Stop immediately and wait for the user's next instruction.",
                                }
                            else:
                                self._current_tool_task = asyncio.create_task(self._dispatch_tool(fc.name, args))
                                try:
                                    result = await self._current_tool_task
                                except asyncio.CancelledError:
                                    if not self._turn_interrupted:
                                        raise
                                    result = {
                                        "status": "error",
                                        "interrupted": True,
                                        "detail": "Interrupted by user (Esc). Stop immediately and wait for the user's next instruction.",
                                    }
                                finally:
                                    self._current_tool_task = None
                            responses.append(
                                types.FunctionResponse(
                                    name=fc.name,
                                    id=fc.id,
                                    response={"result": result},
                                )
                            )
                        # Send video BEFORE send_tool_response so it does not cut off the model's turn
                        if not self._turn_interrupted and self._pending_screen is not None:
                            frame = self._pending_screen
                            self._pending_screen = None
                            self._logger.info("VIDEO_SENT: %d bytes", len(frame))
                            await session.send_realtime_input(
                                video=types.Blob(data=frame, mime_type="image/jpeg")
                            )
                        await session.send_tool_response(function_responses=responses)
                    finally:
                        self.audio.clear_input_queue()
                        self._acting = False
                        self._emit_status("Listening")
            if not received_any:
                break

    async def preview_voice(self, voice_name: str) -> None:
        """Fetch (or reuse cached) 24 kHz PCM sample for voice_name and play it."""
        if not self.config.has_auth():
            raise ValueError("GEMINI_API_KEY or SYLVAN_PROXY_URL is missing.")
        chosen = voice_name.strip() or "Puck"
        pcm = self._preview_cache.get(chosen)

        if pcm is None:
            client = self._genai_client or self.config.build_genai_client()
            preview_cfg = types.LiveConnectConfig(
                response_modalities=["AUDIO"],
                speech_config=types.SpeechConfig(
                    voice_config=types.VoiceConfig(
                        prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=chosen)
                    )
                ),
            )
            buf = bytearray()

            async def _fetch() -> bytes:
                async with client.aio.live.connect(
                    model=self.config.model_id,
                    config=preview_cfg,
                ) as session:
                    await session.send_client_content(
                        turns=types.Content(
                            role="user",
                            parts=[
                                types.Part.from_text(
                                    text="Say warmly and concisely: Hi, I'm Sylvan. Ready whenever you are."
                                )
                            ],
                        ),
                        turn_complete=True,
                    )
                    async for resp in session.receive():
                        if resp.data is not None:
                            buf.extend(resp.data)
                        sc = getattr(resp, "server_content", None)
                        if sc is not None and getattr(sc, "turn_complete", False):
                            break
                return bytes(buf)

            pcm = await asyncio.wait_for(_fetch(), timeout=12.0)
            if pcm:
                self._preview_cache[chosen] = pcm

        if not pcm:
            return

        def _play_pcm() -> None:
            import numpy as np
            import sounddevice as sd

            arr = np.frombuffer(pcm, dtype=np.int16)
            sd.play(arr, samplerate=self.config.audio_output_rate, blocking=True)

        await asyncio.to_thread(_play_pcm)

    def _build_live_config(
        self,
        thinking_level: types.ThinkingLevel,
        use_non_blocking: bool,
    ) -> types.LiveConnectConfig:
        """Build LiveConnectConfig with live local time, profile, and recent working memory."""
        sys_prompt = SYSTEM_PROMPT
        now_local = datetime.now().astimezone()
        home_dir = Path.home()
        sys_prompt += (
            f"\n\nCURRENT LOCAL DATE & TIME: {now_local.strftime('%A, %Y-%m-%d')} "
            f"{now_local.strftime('%I:%M %p').lstrip('0')} ({now_local.strftime('%H:%M')} {now_local.tzname() or ''}). "
            "Call `get_current_datetime()` anytime you need an updated live clock."
            f"\nUSER PATHS: Home={home_dir}, Desktop={home_dir / 'Desktop'}, Downloads={home_dir / 'Downloads'}."
        )
        profile_block = self.actions.profile.format_for_prompt()
        if profile_block:
            sys_prompt += profile_block
        chat_block = self._format_chat_history_for_prompt()
        if chat_block:
            sys_prompt += chat_block
        recent_block = self._format_recent_actions_for_prompt()
        if recent_block:
            sys_prompt += recent_block
        if self.turbo_mode:
            sys_prompt += (
                "\n\nMAX SPEED MODE (ACTIVE): Execute simple 1-2 step tools immediately with zero preamble "
                "and keep replies under 1 short sentence. Only call `think_through(complexity='medium')` "
                "for multi-app or complex workflows where planning avoids wrong clicks."
            )
        if self.audio.speaker_muted:
            sys_prompt += (
                "\n\nSILENT MODE (ACTIVE): Your voice/text output is muted on the user's side. "
                "Perform the requested action in the MINIMUM number of tool calls (usually 1), "
                "then end your turn immediately with a single word 'Done.' (the user will not hear or see it). "
                "NEVER call extra, duplicate, or backup tools (e.g. clicking a link AND calling browser_navigate, "
                "or pressing 'l' AND 'right') once the action has been executed!"
            )

        live_kwargs: dict[str, Any] = {
            "response_modalities": ["AUDIO"],
            "tools": _build_tool_declarations(non_blocking=use_non_blocking),
            "speech_config": types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                        voice_name=self.voice_name or "Puck"
                    )
                )
            ),
            "system_instruction": types.Content(
                parts=[types.Part.from_text(text=sys_prompt)]
            ),
            "input_audio_transcription": types.AudioTranscriptionConfig(),
            "output_audio_transcription": types.AudioTranscriptionConfig(),
        }
        if use_non_blocking:
            live_kwargs["thinking_config"] = types.ThinkingConfig(thinking_level=thinking_level)
        return types.LiveConnectConfig(**live_kwargs)

    async def run(self) -> None:
        """Connect to Gemini Live API and run until stopped or killed."""
        if not self.config.has_auth():
            raise ValueError("GEMINI_API_KEY or SYLVAN_PROXY_URL is missing. Add it to .env next to Sylvan.")

        self._stop_event.clear()
        self.safety.reset_kill_switch()
        self._last_activity = time.monotonic()

        active_key = self._current_api_key()
        client = self.config.build_genai_client(active_key if not self.config.proxy_url else "")
        self._genai_client = client
        self.actions.genai_client = client
        if self.turbo_mode:
            # Force maximum speed: minimal thinking + non-blocking skipped
            thinking_level = types.ThinkingLevel.MINIMAL
            use_non_blocking = False
        else:
            level_name = (self.thinking_level or "DYNAMIC").upper()
            # DYNAMIC keeps Live audio at MINIMAL (instant) while scaling think_through budget per task
            live_level_name = "MINIMAL" if level_name == "DYNAMIC" else level_name
            thinking_level = getattr(types.ThinkingLevel, live_level_name, types.ThinkingLevel.MINIMAL)
            use_non_blocking = thinking_level != types.ThinkingLevel.MINIMAL

        self._emit_status("Connecting...")
        self._logger.info("=== NEW SYLVAN SESSION ===")
        loop = asyncio.get_running_loop()
        audio_task: Optional[asyncio.Task[Any]] = asyncio.create_task(
            asyncio.to_thread(self.audio.start, loop)
        )
        audio_checked = False
        watchdog = asyncio.create_task(self._idle_watchdog_loop())
        self._active_tasks = [watchdog, audio_task]

        try:
            connect_attempt = 0
            while not self._stop_event.is_set() and not self.safety.is_killed():
                live_config = self._build_live_config(thinking_level, use_non_blocking)
                ctx = client.aio.live.connect(
                    model=self.config.model_id,
                    config=live_config,
                )
                session = None
                try:
                    connect_timeout = 5.0 if connect_attempt == 0 else 10.0
                    session = await asyncio.wait_for(ctx.__aenter__(), timeout=connect_timeout)
                    connect_attempt = 0
                    if not audio_checked and audio_task is not None:
                        await audio_task
                        audio_checked = True
                        if self.audio.mic_error:
                            self._logger.warning("MIC_OPEN_FALLBACK: %s", self.audio.mic_error)
                            self._emit_transcript("System", "Mic unavailable — text mode active.")
                    self._session = session
                    self._connected_event.set()
                    self._emit_status("Listening")
                    tasks = [
                        asyncio.create_task(self._send_audio_loop(session)),
                        asyncio.create_task(self._watch_screen_loop(session)),
                        asyncio.create_task(self._receive_loop(session)),
                    ]
                    self._active_tasks = [watchdog, *tasks]
                    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for task in pending:
                        task.cancel()
                    for task in done:
                        if not task.cancelled() and task.exception():
                            raise task.exception()  # type: ignore[misc]
                except Exception as exc:
                    if self._stop_event.is_set() or self.safety.is_killed():
                        break
                    connect_attempt += 1
                    self._logger.warning("SESSION_RECONNECT: %s", exc)
                    if self._is_quota_error(exc) and self._rotate_api_key(str(exc)):
                        client = self._genai_client  # type: ignore[assignment]
                    self._connected_event.clear()
                    self._session = None
                    self._acting = False
                    self._last_tool_sig = None
                    self._pending_screen = None
                    await asyncio.sleep(0.3)
                    continue
                finally:
                    if session is not None:
                        try:
                            await ctx.__aexit__(None, None, None)
                        except Exception:
                            pass

                if not self._stop_event.is_set() and not self.safety.is_killed():
                    self._logger.info("SESSION_KEEPALIVE_RECONNECT")
                    self._connected_event.clear()
                    self._session = None
                    self._acting = False
                    self._last_tool_sig = None
                    self._pending_screen = None
                    await asyncio.sleep(0.2)
        finally:
            if audio_task is not None and not audio_task.done():
                audio_task.cancel()
            self._active_tasks.clear()
            watchdog.cancel()
            self._connected_event.clear()
            self._session = None
            self.audio.stop()
            self._emit_status("Idle")

    def stop(self) -> None:
        """Request immediate shutdown of the active session and cancel running tasks."""
        self._stop_event.set()
        self.audio.clear_output_buffer()
        self.audio.clear_input_queue()
        for task in list(self._active_tasks):
            if not task.done():
                task.cancel()
