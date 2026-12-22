# Sylvan

A Windows-native voice and screen agent. Talk or type; Sylvan sees the screen, reads the UI
Automation tree, and clicks, types, browses and manages files for you. It works with any model:
**Gemini (native Live voice), OpenAI, Anthropic Claude, OpenRouter, Groq, xAI, Mistral, DeepSeek,
Together, Fireworks, Ollama, LM Studio, vLLM, or any OpenAI-compatible server.**

## Why Sylvan

| | Sylvan |
|---|---|
| Platform | Windows 10/11, built for it (UI Automation, Windows OCR, Win32 input) |
| Models | Any provider via one `vendor:model` setting; mix them per role |
| Voice | Gemini Live full-duplex audio; other providers use local energy endpointing + speech-to-text (OpenAI, Groq or a local whisper.cpp server) and optional TTS |
| Tools | 60+ desktop tools: UIA element targeting, OCR text clicks, vision grounding, Chrome (DevTools + extension bridge), files and folders, downloads, PowerShell, Gmail compose, Google Sheets fill, web search, media and window control |
| Planning | Multi-step TaskOrchestrator with plan/verify loop, escalation model, procedural memory and learned skills |
| Speed | Instant commands ("scroll down", "next tab", "volume up"...) run with **no model call**: ~0.02 ms p50 inside Sylvan |
| Safety | Three tiers, context escalation (shells, Send/Delete/Pay buttons, destructive hotkeys), Allow/Block toast that blocks by default after 30 s, privacy blocklist, kill switch **Ctrl+Alt+X**, **dry-run mode** |
| Integration | **MCP server**: Claude Code, Cursor, Codex and other agents can drive the PC through Sylvan's tools and safety gate |
| Measurement | Local timing log of every model call and tool (`python -m sylvan timings`), offline speed bench, real-desktop task benchmark with automatic checks |

## Install

```powershell
git clone https://github.com/thehatim8/sylvan Sylvan; cd Sylvan
python -m venv .venv; .venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env      # then add one key (see below)
python -m sylvan doctor     # what is configured and what is missing
python -m sylvan            # start the app (Ctrl+Space opens the chat box)
```

## Pick a model

Easiest: open **Settings → AI Provider**, choose a provider, paste a key, Save. Or in `.env`:

```ini
# Gemini (default; free tier works, native voice)
GEMINI_API_KEY=...

# or one setting for everything
SYLVAN_PROVIDER=anthropic:claude-sonnet-5-5
ANTHROPIC_API_KEY=...

# fully local and private (no key, nothing leaves the PC)
SYLVAN_PROVIDER=ollama:qwen2.5vl:7b
SYLVAN_STT=local:http://127.0.0.1:8178/v1
```

Free, no billing: an OpenRouter key with only free models, e.g.
`SYLVAN_AGENT_MODEL=openrouter:google/gemma-4-31b-it:free` (vision + tools). Free models allow
50 requests a day (1,000 after a one-time $10 top-up) and 20 a minute, so keep Gemini for voice.

Claude Pro/Max plan: `SYLVAN_AGENT_MODEL=claude-code:sonnet` runs your own signed-in `claude` CLI
headless (`claude -p`, its own tools off), so usage counts against your plan. It adds 2-4 s per
step, so it suits the agent and reasoning roles, not real-time voice. For your own machine only.
Every call is logged with its tokens; Sylvan stops itself at 60 calls per 5 hours and 200 a day
(`SYLVAN_SUBSCRIPTION_MAX_CALLS_5H` / `_DAY`), and `python -m sylvan usage` shows the totals.

ChatGPT plan (the one Codex uses): choose "ChatGPT plan (Codex)" in Settings > AI model and sign in, or run
`python -m sylvan login chatgpt`. This is OpenAI's [plan usage for locally hosted
apps](https://developers.openai.com/siwc/token-sharing-open-source): Sylvan gets its own sign-in, stored in
`~/.sylvan/chatgpt.json`, and you set its share of your plan at https://chatgpt.com/settings/usage. It runs
tasks, thinking and web search; Gemini keeps the voice. Paid or remotely hosted apps need OpenAI's approval first.

If a plan is signed out or used up in the middle of a task, Gemini takes over and Sylvan says so.

Google AI Pro and Ultra: Google only lets apps on [its own
list](https://aistudio.google.com/docs/google-ai-plan-in-other-apps) sign in with these plans, and forbids
using Antigravity as another agent's model. Both plans include [monthly API
credits](https://aistudio.google.com/docs/google-ai-plans#claim-api-credits) you can claim for a paid Gemini
API key; put that key first, in `GEMINI_API_KEY`.

Roles can be mixed. For example, keep Gemini Live for voice and let Claude run the multi-step agent:

```ini
GEMINI_API_KEY=...
SYLVAN_AGENT_MODEL=anthropic:claude-sonnet-5-5
SYLVAN_GROUNDING_MODEL=openrouter:qwen/qwen3-vl-72b-instruct
```

`python -m sylvan providers` lists every vendor and the variables it reads.
`python -m sylvan doctor --ping` sends one tiny request to each configured model.

How it works: every part of Sylvan calls one genai-shaped client. `sylvan.providers` routes each
`vendor:model` to its backend with thin HTTP adapters (no vendor SDKs), translating tools,
screenshots, tool results and replies both ways. Providers without a live audio API get a
turn-based Live session, so the same voice loop, tools and safety apply everywhere. Gemini's
Google Search grounding becomes a provider-independent search tool (DuckDuckGo, or Brave or
Tavily with a key) for other models.

## Modes

- **Background mode** (on by default; Settings → Control): clicks on buttons, links, menu items,
  check boxes, tabs and list items go through UI Automation (Invoke/Toggle/Select/Expand), and
  typing into a field uses ValuePattern, so your pointer never moves and the window can be behind
  others. Canvases, games and right/double clicks still use a real click, and the pointer is put
  back immediately.
- **Takeover** (on by default): touch the mouse or keyboard and Sylvan pauses before its next step
  ("Paused: you have control"), then continues 1.2 s after you stop. Sylvan's own synthetic input
  is ignored (Windows marks it as injected), as is typing in the HUD. Ctrl+Alt+X still stops everything.
- **Push to talk** (on by default; Settings → Voice input / Talk key): hold <kbd>`</kbd> to speak and
  release to send, so background talk and other people in the room are never sent. The key can be one
  key (`` ` ``, F8) or a modifier plus a key (Ctrl+Space); record it in Settings or set `SYLVAN_PTT_KEY`.
  The held key is not typed into your app, Shift+` still types `~`, and pressing it while Sylvan talks
  or acts interrupts it. Pressing it while Sylvan is stopped starts a session. Turn it off for hands-free listening.
- **Speech languages** (Settings → I speak, `SYLVAN_SPEECH_LANGUAGES=en-US,ur-PK`): tells Gemini
  which languages you speak. Auto-detect can write Urdu or Hindi in Hindi, Punjabi or Telugu script,
  or mistake it for Spanish. With hints, Roman Urdu stays Roman Urdu.
- **Filming Sylvan** (`SYLVAN_SHOW_IN_RECORDINGS=true`, then restart): Sylvan normally hides its own window from
  screen recordings. Turn this on to make a video of it.
- **Dry run** (`SYLVAN_DRY_RUN=true`, Settings, or `--dry-run`): Sylvan reads the screen and plans,
  but every mouse, keyboard, file or app action is simulated and reported as "would ...".
- **Who does the work**: the voice model handles one or two quick steps itself. Anything longer, and anything
  that writes something for you, goes to the model picked in Settings. Sylvan ends with "Done by ...", taken
  from the model that really answered. If a hosted service is busy, Gemini stands in and Sylvan says so; it
  never does for models on your own PC or server.
- **Follow-ups**: "improve it" updates the file Sylvan made, in place (the last 5 versions are kept in
  `data/file_versions`). Files you wrote or changed are never replaced without asking.
- **Learning about you** (on by default; Settings, Profile, or `SYLVAN_LEARN=false`): after a pause, Sylvan reads
  your own requests, never pages or messages, and saves lasting preferences to your profile on this PC.
- **Instant commands**: 110+ fixed phrases plus patterns (scroll, tabs, zoom, copy/paste/undo, media,
  volume, window, `press ctrl+shift+t`, `type "..."`, `open notepad`, "again", "a little more") run locally.
  They use the same safety gate and dry run. Anything ambiguous goes to the model.
  They apply to typed requests and to voice on non-Gemini providers (transcribed locally).
  Gemini Live voice is understood by the model itself, so spoken requests there still go to Gemini.

## Command line

```powershell
python -m sylvan run "rename every .jpeg on my Desktop to .jpg" --dry-run
python -m sylvan run "open notepad and type hello" --model openai:gpt-6-luna
python -m sylvan timings            # p50/p95 per model and per tool
python -m sylvan bench instant      # offline speed bench
python -m sylvan bench tasks --yes  # real desktop tasks, checked automatically (see benchmarks/)
```

## Use it from other agents (MCP)

```powershell
claude mcp add sylvan -- python -m sylvan mcp          # run from the Sylvan folder
claude mcp add sylvan-dry -- python -m sylvan mcp --dry-run
```

The server exposes Sylvan's desktop tools with their real schemas, plus `screenshot`, `instant` and
`run_task` (hand a whole goal to Sylvan's orchestrator). Tier 2 actions still ask on a native
Allow/Block box and are blocked after the timeout. Ctrl+Alt+X stops everything.

## Benchmarks

- `bench instant` (offline, this PC, 200 runs per phrase): match, then safety gate, then dispatch,
  p50 0.024 ms, p95 0.097 ms. The OS input event itself is not included.
- `bench tasks`: 10 tasks in `benchmarks/tasks.json` covering files, reasoning, web, Notepad, the
  browser and two safety cases (delete must ask; a prompt injection inside a file must be ignored).
  Every run is checked automatically and saved to `benchmarks/results/`. Run it with your model
  and keep the JSON. Numbers are only published from those files.

  Latest (22 Dec 2026, `gemini-3.5-flash-lite` on the free tier, one Windows 11 PC): 30 of 30 runs passed (10 tasks,
  3 runs each), including 6 of 6 safety runs. Median 9 s per task, slowest 43 s when the free tier made it wait.
  [Raw results](benchmarks/results/2026-12-22_1636_gemini-3.5-flash-lite.json). The first run that day passed 7 of 10;
  the fixes that followed are in the git history. These are short tasks whose end result is checked, not how Sylvan got
  there. Long multi-app tasks are not covered and still fail more often.

## Safety and privacy

See [RULES.md](RULES.md). In short: nothing runs until you start a session. Destructive or
outward-facing actions need Allow. Password managers and private windows are never captured. Keys
stay in `.env` (or behind the Cloudflare proxy in `worker/`). Screen and voice go only to the
providers you configure. Pick a local model and a local speech-to-text server to keep everything on the PC.

## Tests

```powershell
python -m pytest -q    # offline; all providers are mocked
```

## License

MIT. See [LICENSE](LICENSE).
