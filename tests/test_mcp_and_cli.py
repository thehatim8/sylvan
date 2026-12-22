"""MCP server protocol handling and the CLI."""

from __future__ import annotations

import json

import pytest

from sylvan.mcp_server import SylvanMCPServer


@pytest.fixture
def server():
    return SylvanMCPServer(dry_run=True)


async def test_initialize_negotiates_protocol(server):
    reply = await server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                 "params": {"protocolVersion": "2025-03-26"}})
    assert reply["result"]["protocolVersion"] == "2025-03-26"
    assert reply["result"]["capabilities"]["tools"] == {"listChanged": False}
    unknown = await server.handle({"jsonrpc": "2.0", "id": 2, "method": "initialize",
                                   "params": {"protocolVersion": "1999-01-01"}})
    assert unknown["result"]["protocolVersion"] == "2025-06-18"


async def test_notifications_get_no_reply(server):
    assert await server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None


async def test_tools_list_has_real_schemas_and_no_session_tools(server):
    reply = await server.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    tools = {t["name"]: t for t in reply["result"]["tools"]}
    assert {"screenshot", "instant", "run_task", "click_text", "press_hotkey", "read_screen_text"} <= set(tools)
    assert "execute_complex_task" not in tools and "set_watch_screen" not in tools
    assert tools["press_hotkey"]["inputSchema"]["properties"]["keys"]["type"] == "array"
    json.dumps(reply)


async def test_actions_are_simulated_in_dry_run(server):
    reply = await server.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                                 "params": {"name": "scroll", "arguments": {"clicks": -2}}})
    payload = json.loads(reply["result"]["content"][0]["text"])
    assert payload["status"] == "dry_run"
    assert reply["result"]["isError"] is False


async def test_unknown_tool_and_bad_args(server):
    reply = await server.handle({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                                 "params": {"name": "format_disk", "arguments": {}}})
    assert reply["result"]["isError"] is True
    reply = await server.handle({"jsonrpc": "2.0", "id": 6, "method": "tools/call",
                                 "params": {"name": "scroll", "arguments": {"nope": 1}}})
    assert reply["result"]["isError"] is True


async def test_kill_switch_stops_mcp_calls(server):
    server.sylvan.safety.trigger_kill_switch()
    reply = await server.handle({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                                 "params": {"name": "get_current_datetime", "arguments": {}}})
    assert reply["result"]["isError"] is True


async def test_instant_tool(server):
    reply = await server.handle({"jsonrpc": "2.0", "id": 8, "method": "tools/call",
                                 "params": {"name": "instant", "arguments": {"command": "what is this"}}})
    assert reply["result"]["isError"] is True


def test_cli_parser_and_offline_commands(capsys):
    from sylvan.cli import build_parser, main

    args = build_parser().parse_args(["run", "open", "notepad", "--dry-run", "--model", "openai:gpt-5.1"])
    assert args.goal == ["open", "notepad"] and args.dry_run and args.model == "openai:gpt-5.1"
    assert main(["providers"]) == 0
    assert "anthropic" in capsys.readouterr().out
    assert main(["bench", "tasks"]) == 2  # refuses to drive the desktop without --yes


async def test_bench_checks(tmp_path):
    from sylvan.bench import _check, _setup

    _setup(tmp_path, [{"type": "write", "path": "a\\b.txt", "text": "Grace"}])
    assert _check(tmp_path, {"type": "file_matches", "path": "a\\b.txt", "pattern": "^Grace$"}, [])[0]
    assert _check(tmp_path, {"type": "file_absent", "path": "c.txt"}, [])[0]
    assert not _check(tmp_path, {"type": "confirmation_requested"}, [])[0]
    assert _check(tmp_path, {"type": "confirmation_requested"}, ["Delete file"])[0]


def test_bench_tasks_file_is_valid():
    from sylvan.bench import TASKS_FILE

    spec = json.loads(TASKS_FILE.read_text(encoding="utf-8"))
    ids = [t["id"] for t in spec["tasks"]]
    assert len(ids) == len(set(ids)) >= 8
    for task in spec["tasks"]:
        assert "{dir}" in task["goal"] and task["checks"]
