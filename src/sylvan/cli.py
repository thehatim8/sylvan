"""Command line for Sylvan.

    python -m sylvan                      the desktop app (HUD, voice, hotkeys)
    python -m sylvan doctor [--ping]      what is configured, what is missing, how to fix it
    python -m sylvan run "goal" [--dry-run] [--model vendor:model]
    python -m sylvan mcp [--dry-run]      MCP server for Claude Code, Cursor, Codex ...
    python -m sylvan bench instant|tasks  rerunnable benchmarks
    python -m sylvan timings              p50/p95 of every model call and tool from logs/timings.jsonl
    python -m sylvan providers            supported providers and the env vars they read
    python -m sylvan login chatgpt        use your ChatGPT plan (the one Codex uses); logout chatgpt undoes it
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import os
import sys
from typing import Any, Optional


def _print(text: str = "") -> None:
    try:
        print(text)
    except UnicodeEncodeError:
        print(text.encode("ascii", "replace").decode("ascii"))


# ------------------------------------------------------------------ doctor


def _check_imports() -> list[tuple[str, bool, str]]:
    rows = []
    for mod, why in (
        ("google.genai", "Gemini + shared types"),
        ("httpx", "other providers"),
        ("PySide6", "HUD"),
        ("uiautomation", "UI Automation tree"),
        ("winocr", "on-screen text (OCR)"),
        ("sounddevice", "microphone / speaker"),
        ("mss", "screen capture"),
        ("pynput", "hotkeys, kill switch"),
    ):
        try:
            importlib.import_module(mod)
            rows.append((mod, True, why))
        except Exception as exc:  # noqa: BLE001
            rows.append((mod, False, f"{why}: {str(exc)[:80]}"))
    return rows


async def _ping(model: str, live: bool = False) -> tuple[bool, str]:
    """Ask one model for a word. The Gemini voice model only takes live connections, so for it one is opened instead."""
    from sylvan.config import load_config

    client = load_config().build_genai_client()
    try:
        if live and client.resolve(model).is_gemini:
            async def _open() -> None:
                async with client.aio.live.connect(model=model, config={"response_modalities": ["AUDIO"]}):
                    pass

            await asyncio.wait_for(_open(), 30)
            return True, "ready (voice connection opened)"
        resp = await asyncio.wait_for(
            client.aio.models.generate_content(model=model, contents="Reply with the single word: ready"), 30
        )
        from sylvan.providers import PLAN_VENDORS, parse_model_spec

        answered = str(getattr(resp, "model_version", "") or "")
        if parse_model_spec(model).vendor in PLAN_VENDORS and parse_model_spec(answered).vendor not in PLAN_VENDORS:
            return False, f"the plan did not answer; Gemini ({answered or 'backup'}) did"
        return True, (getattr(resp, "text", "") or "").strip()[:40]
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)[:160]


def cmd_doctor(args: argparse.Namespace) -> int:
    from sylvan.config import PROJECT_ROOT, load_config
    from sylvan.providers import parse_model_spec, vendor_base_url, vendor_ready
    from sylvan.providers.speech import SpeechToText, TextToSpeech

    cfg = load_config()
    problems: list[str] = []
    _print(f"Sylvan doctor  (settings: {PROJECT_ROOT / '.env'})\n")
    _print("Models")
    fallback = cfg.fallback_spec()
    roles = {**cfg.model_roles(), "grounding": cfg.grounding_model_id}
    for role, raw in roles.items():
        spec = parse_model_spec(raw)
        routed = spec
        note = ""
        if spec.is_gemini and not cfg.gemini_ready() and fallback is not None:
            routed, note = fallback, f"  (Gemini has no key: runs on {fallback})"
        ok, why = vendor_ready(routed.vendor) if not routed.is_gemini else (cfg.gemini_ready(), "GEMINI_API_KEY")
        mark = "ok " if ok else "!! "
        where = vendor_base_url(routed.vendor) if not routed.is_gemini else ("proxy " + cfg.proxy_url if cfg.proxy_url else "Google AI Studio")
        _print(f"  {mark}{role:11} {raw}{note}\n       -> {routed.vendor} @ {where}" + ("" if ok else f"   [{why}]"))
        if not ok:
            problems.append(f"{role} model {raw}: {why}")
    live = parse_model_spec(cfg.model_id)
    if not live.is_gemini or (not cfg.gemini_ready() and fallback):
        _print("\n  Live voice: turn-based mode (no native audio session for this provider)")
        try:
            stt = SpeechToText.from_env()
        except ValueError as exc:
            stt = None
            problems.append(str(exc))
        tts = TextToSpeech.from_env()
        _print(f"     speech to text: {stt.label if stt else 'off (typed requests only; set SYLVAN_STT)'}")
        _print(f"     text to speech: {tts.model + ' / ' + tts.voice if tts else 'off (text replies)'}")
    _print("\nModes")
    _print(f"  dry run:          {'ON (nothing on the PC changes)' if cfg.dry_run else 'off'}   SYLVAN_DRY_RUN")
    _print(f"  instant commands: {'on' if cfg.instant_commands else 'off'}   SYLVAN_INSTANT_COMMANDS")
    _print(f"  timings log:      {os.getenv('SYLVAN_TIMINGS', 'true')}   logs/timings.jsonl")
    search = "Brave" if os.getenv("BRAVE_API_KEY") else "Tavily" if os.getenv("TAVILY_API_KEY") else "DuckDuckGo (keyless)"
    _print(f"  web search (non-Gemini models): {search}")
    _print("\nComponents")
    for mod, ok, why in _check_imports():
        _print(f"  {'ok ' if ok else '!! '}{mod:14} {why}")
        if not ok:
            problems.append(f"missing package {mod}: pip install -r requirements.txt")
    if args.ping:
        _print("\nPing (sends one short request per model; may cost a fraction of a cent)")
        seen = set()
        for role, raw in roles.items():
            if raw in seen:
                continue
            seen.add(raw)
            ok, detail = asyncio.run(_ping(raw, live=role == "live"))
            _print(f"  {'ok ' if ok else '!! '}{raw}: {detail}")
            if not ok:
                problems.append(f"{raw} did not answer: {detail}")
    _print("")
    if problems:
        _print("To fix:")
        for p in problems:
            _print(f"  - {p}")
        if not cfg.has_auth():
            _print(f"  - {cfg.auth_hint()}")
        return 1
    _print("Everything needed is configured.")
    return 0


# ------------------------------------------------------------------ run / mcp / bench / timings


def cmd_run(args: argparse.Namespace) -> int:
    from sylvan.headless import build_headless, start_kill_switch

    goal = " ".join(args.goal).strip()
    if not goal:
        _print("Give a goal, e.g.  python -m sylvan run \"open notepad and type hello\"")
        return 2

    def show(role: str, text: str) -> None:
        _print(f"[{role}] {text}")

    sylvan = build_headless(model=args.model, dry_run=args.dry_run, on_transcript=show)
    start_kill_switch(sylvan.safety)
    _print(f"Sylvan run ({'DRY RUN, ' if sylvan.safety.dry_run else ''}model {sylvan.config.agent_model_id}). "
           "Ctrl+Alt+X stops everything.")
    result = asyncio.run(sylvan.run_task(goal))
    _print(json.dumps({k: v for k, v in result.items() if k in ("status", "summary", "steps")}, indent=2))
    return 0 if result.get("status") == "ok" else 1


def cmd_mcp(args: argparse.Namespace) -> int:
    from sylvan.mcp_server import main as mcp_main

    return mcp_main((["--dry-run"] if args.dry_run else []) + (["--model", args.model] if args.model else []))


def cmd_bench(args: argparse.Namespace) -> int:
    from sylvan import bench

    if args.suite == "instant":
        report = asyncio.run(bench.bench_instant(runs=args.runs or 200))
        _print(f"{'command':24} {'p50 ms':>8} {'p95 ms':>8}")
        for phrase, row in report["phrases"].items():
            _print(f"{phrase:24} {row['p50_ms']:>8.3f} {row['p95_ms']:>8.3f}")
        _print(f"\noverall p50 {report['overall_p50_ms']} ms, p95 {report['overall_p95_ms']} ms "
               "(match + safety gate + dispatch; the OS input event itself is not included)")
        return 0
    if not args.yes:
        _print("The task benchmark drives your real desktop (opens apps, types, clicks) for several minutes.\n"
               "Save your work, then rerun with --yes. Ctrl+Alt+X stops it.")
        return 2
    from sylvan.headless import start_kill_switch
    from sylvan.safety import SafetyPolicy

    start_kill_switch(SafetyPolicy())
    report = asyncio.run(bench.bench_tasks(
        model=args.model, runs=args.runs or 1, kinds=args.kind or None, only=args.only or None,
    ))
    _print("\n" + bench.markdown_summary(report))
    _print(f"\nRaw results: {report['file']}")
    return 0


def cmd_timings(_args: argparse.Namespace) -> int:
    from sylvan.telemetry import summarize

    _print(summarize())
    return 0


def cmd_usage(_args: argparse.Namespace) -> int:
    import sylvan.config  # noqa: F401 - loads .env (caps)
    from sylvan.providers.usage import summary

    _print(summary())
    return 0


def cmd_providers(_args: argparse.Namespace) -> int:
    import sylvan.config  # noqa: F401 - loads .env
    from sylvan.providers import PLAN_VENDORS, VENDORS, vendor_base_url, vendor_ready

    _print("Use any of these as SYLVAN_PROVIDER=<vendor>:<model> (or per role: SYLVAN_MODEL, SYLVAN_AGENT_MODEL ...)\n")
    for vendor, (_base, key_env, kind) in VENDORS.items():
        ok, why = vendor_ready(vendor)
        base = vendor_base_url(vendor) or ("Google AI Studio" if vendor == "gemini" else "(set base URL)")
        needs = key_env or ("your plan's sign-in" if vendor in PLAN_VENDORS else "none (local)")
        _print(f"  {'ok ' if ok else '-- '}{vendor:11} {kind:10} key: {needs:22} {base}")
    return 0


def cmd_login(args: argparse.Namespace) -> int:
    from sylvan.providers import chatgpt_auth

    _print("Opening your browser. Sign in to ChatGPT there and allow Sylvan to use your plan.")
    try:
        done = chatgpt_auth.sign_in(new_account=args.new_account)
    except KeyboardInterrupt:
        _print("Cancelled.")
        return 1
    except Exception as exc:  # noqa: BLE001 - show the reason, not a traceback
        _print(f"Not signed in: {exc}")
        return 1
    _print(f"Signed in as {done['email'] or 'your ChatGPT account'}. Choose ChatGPT plan in Settings > AI model.")
    if done["models"]:
        _print("Models on your plan: " + ", ".join(done["models"]))
    _print(f"Set how much of your plan Sylvan may use: {chatgpt_auth.USAGE_URL}")
    return 0


def cmd_logout(_args: argparse.Namespace) -> int:
    from sylvan.providers import chatgpt_auth

    if chatgpt_auth.sign_out():
        _print("Signed out of ChatGPT.")
    else:
        _print(f"Signed out on this PC, but OpenAI could not confirm it. You can also disconnect Sylvan at {chatgpt_auth.USAGE_URL}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sylvan", description="Sylvan: Windows voice & screen agent.")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("app", help="start the desktop app (default)")
    d = sub.add_parser("doctor", help="check configuration")
    d.add_argument("--ping", action="store_true", help="send one short request to each configured model")
    r = sub.add_parser("run", help="run one task without the HUD")
    r.add_argument("goal", nargs="+")
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--model", default="")
    m = sub.add_parser("mcp", help="MCP server over stdio")
    m.add_argument("--dry-run", action="store_true")
    m.add_argument("--model", default="")
    b = sub.add_parser("bench", help="benchmarks")
    b.add_argument("suite", choices=["instant", "tasks"])
    b.add_argument("--model", default="")
    b.add_argument("--runs", type=int, default=0)
    b.add_argument("--kind", action="append", help="files, web, desktop, safety (repeatable)")
    b.add_argument("--only", action="append", help="task id (repeatable)")
    b.add_argument("--yes", action="store_true", help="confirm the task benchmark may drive the desktop")
    sub.add_parser("timings", help="latency summary from logs/timings.jsonl")
    sub.add_parser("providers", help="list supported providers")
    sub.add_parser("usage", help="calls and tokens used on your plans (ChatGPT, Claude)")
    li = sub.add_parser("login", help="sign in to use your ChatGPT plan")
    li.add_argument("service", choices=["chatgpt"])
    li.add_argument("--new-account", action="store_true", help="sign in with a different ChatGPT account")
    sub.add_parser("logout", help="sign out of ChatGPT").add_argument("service", choices=["chatgpt"])
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    from sylvan.net import prefer_ipv4

    prefer_ipv4()
    args = build_parser().parse_args(argv)
    handlers: dict[str, Any] = {
        "doctor": cmd_doctor, "run": cmd_run, "mcp": cmd_mcp, "bench": cmd_bench,
        "timings": cmd_timings, "providers": cmd_providers, "usage": cmd_usage, "login": cmd_login, "logout": cmd_logout,
    }
    if args.command in (None, "app"):
        from sylvan.main import main as app_main

        return app_main()
    return handlers[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
