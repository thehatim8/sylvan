# Sylvan — Application Rulebook

> [!IMPORTANT]
> This rulebook defines the safety, privacy, quota, and engineering boundaries for **Sylvan**. Every module, tool, and prompt in `d:\Coding\Sylvan` must enforce these rules.

---

## 1. Core Identity & Purpose
- **What Sylvan Is:** A lightweight, Windows-native voice- and text-driven desktop assistant powered by Google AI Studio's **Gemini Live API** (Free Tier), with full access to see the screen, inspect the Windows UI Automation tree, control the cursor/keyboard, open/close any app, and manage files/folders.
- **What Sylvan Is Not:** Sylvan is **not** an autonomous background daemon. It only observes or acts when explicitly activated by the user, with clear visual state feedback on the HUD.

---

## 2. Action Safety & Permission Tiers

Every Windows tool exposed to Gemini is classified into one of three active tiers in `safety.py`:

| Tier | Category | Examples | Policy |
| :--- | :--- | :--- | :--- |
| **Tier 0** | **Read-Only Observation** | Capture screenshot, read active window title, inspect UI Automation (UIA) tree, list files/processes, read clipboard | **Auto-allowed** while a session is active |
| **Tier 1** | **Standard Desktop Control** | Move/click cursor anywhere on screen, tap UI elements, type text, scroll, switch windows, open any app/URL | **Auto-allowed** while a session is active; logged in real time |
| **Tier 2** | **High-Risk / Destructive (Allow / Block Toast)** | Delete files or folders, overwrite files, close/kill apps or processes, run PowerShell/CMD commands, modify system settings, send messages/emails, submit forms | **Interactive Toast Gate**: Pops a Windows-style toast notification with **Allow** and **Block** buttons. Execution pauses until clicked:<br>• **Allow** -> executes the action.<br>• **Block** -> cancels the action and tells Sylvan it was blocked by the user. |

> **Hard Safety Guardrails (Always On):**
> - **Self-Protection:** Sylvan will not delete or overwrite its own running `safety.py` or `RULES.md` mid-session without manual editing.
> - **Timeout Default-Deny:** If an **Allow / Block** toast is ignored for 30 seconds, it automatically defaults to **Block** so nothing destructive happens unattended.

---

## 3. Emergency Kill Switch & Fail-Safes
1. **Global Kill Switch (`Ctrl+Alt+X`):** Immediately aborts any in-flight tool execution, auto-blocks any pending toast confirmation, mutes the microphone, stops speaker playback, and closes the active Gemini Live session.
2. **Pre-Action Gate:** Every mouse, keyboard, app, or file action checks `kill_switch_event.is_set()` immediately before executing.
3. **HUD Panic Button:** A visible Stop/Mute button on the floating HUD provides one-click interruption at all times.

---

## 4. Privacy & Data Handling Rules
1. **Zero Silent Recording:** Microphone capture and screen frame streaming **only** run when the user toggles a session active. The floating HUD always displays the current state (`Idle`, `Listening`, `Speaking`, `Waiting Approval`, `Paused`).
2. **No Persistent Media Storage:** Raw microphone audio and screen frames are streamed in memory only—never written to disk unless debug capture is explicitly enabled.
3. **Sensitive Window Exclusion:** If the active foreground window matches a configurable privacy blocklist (e.g., `1Password`, `Bitwarden`, `KeePass`, `InPrivate`, `Incognito`, `Windows Security`), screen streaming automatically pauses until focus leaves that window.
4. **Secret Hygiene:** `GEMINI_API_KEY` lives in `.env` (gitignored)—never hardcoded in source files.

---

## 5. Free-Tier Quota & Bandwidth Rules (65,000 TPM Cap)
Because Sylvan targets the **Google AI Studio Free Tier** (65,000 tokens per minute for Live API):
1. **Smart Screen Sampling:** Capture at low cadence or on-demand (when the user speaks or before/after a tool call) rather than continuous high-FPS video.
2. **Resolution & Compression Cap:** Resize screenshots to max **1280x720** (maintaining aspect ratio) and encode as **JPEG (quality 70)** before sending.
3. **UIA-First Context:** Send compact **Windows UI Automation (UIA)** element trees (text + bounding-box center coordinates) alongside screenshots so cursor clicks are pixel-accurate.
4. **Session Idle Timeout:** Automatically pause media streaming after 60 seconds of inactivity to prevent accidental quota burn.

---

## 6. Engineering & Code Quality Standards
- **Async-First Architecture:** Keep the Gemini Live WebSocket (`client.aio.live.connect`), audio I/O, toast notifications, and PySide6 HUD decoupled via `asyncio` so the UI never freezes.
- **Structured Tool Responses:** Every tool returns a consistent JSON-serializable dict: `{"status": "ok" | "blocked" | "error", "detail": ...}`.
- **Testability:** Safety policy, toast gate logic, screen resizing, UIA parsing, and file/app tool guards must have offline unit tests runnable without an API key.
