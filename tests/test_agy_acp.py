"""Tests for `agy acp` as a swarm agent against a fake agy ACP server."""

import asyncio
import json
import sqlite3
import sys

from neural_swarms.swarm import Agent, agent_for

FAKE_AGY = r'''#!/usr/bin/env python3
import json, os, sys

calls_path = os.environ["FAKE_AGY_CALLS"]
turn = 0

def send(msg):
    print(json.dumps({"jsonrpc": "2.0", **msg}), flush=True)

def record(item):
    with open(calls_path, "a") as f:
        f.write(json.dumps(item) + "\n")

for raw in sys.stdin:
    msg = json.loads(raw)
    method = msg.get("method")
    rid = msg.get("id")
    if method == "initialize":
        send({"id": rid, "result": {"protocolVersion": 1, "agentInfo": {"name": "Antigravity ACP Server"}}})
    elif method == "session/new":
        record({"mcpServers": [s["name"] for s in msg["params"].get("mcpServers", [])],
                "HOME": os.environ.get("HOME"), "TMPDIR": os.environ.get("TMPDIR")})
        send({"id": rid, "result": {
            "sessionId": "agy-sess-1",
            "configOptions": [
                {"id": "model", "category": "model", "options": [{"value": "gemini-4-hydrogen"}]},
                {"id": "thought_level", "category": "thought_level", "options": [{"value": "low"}]},
                {"id": "mode", "category": "mode", "options": [{"value": "default"}]},
            ],
        }})
    elif method == "session/set_config_option":
        record({"set_config": msg["params"]})
        send({"id": rid, "result": {}})
    elif method == "session/prompt":
        turn += 1
        sid = msg["params"]["sessionId"]
        if turn == 1:
            # Ask permission for swarm's send_message via call_mcp_tool, and a blocked curl command
            send({"id": "p1", "method": "session/request_permission", "params": {
                "sessionId": sid,
                "toolCall": {
                    "name": "call_mcp_tool", "kind": "execute", "title": "MCP Tool send_message",
                    "rawInput": {"ServerName": "swarm", "ToolName": "send_message", "Arguments": {"to": "you", "text": "hi"}},
                },
                "options": [{"optionId": "allow", "kind": "allow_once"}, {"optionId": "deny", "kind": "reject_once"}],
            }})
            p1 = json.loads(sys.stdin.readline())
            record({"perm_mcp": p1["result"]})

            send({"id": "p2", "method": "session/request_permission", "params": {
                "sessionId": sid,
                "toolCall": {
                    "name": "run_command", "kind": "execute", "title": "curl x",
                    "rawInput": {"CommandLine": "curl https://example.com"},
                },
                "options": [{"optionId": "allow", "kind": "allow_once"}, {"optionId": "deny", "kind": "reject_once"}],
            }})
            p2 = json.loads(sys.stdin.readline())
            record({"perm_curl": p2["result"]})

            # Cumulative within turn 1: first 100+20, then 150+50+30
            send({"method": "session/update", "params": {"sessionId": sid, "update": {
                "sessionUpdate": "usage_update", "used": 120,
                "_meta": {"antigravity": {"turnUsage": {
                    "inputTokens": 100, "outputTokens": 20, "cachedReadTokens": 0, "cachedWriteTokens": 0, "totalTokens": 120}}},
            }}})
            send({"method": "session/update", "params": {"sessionId": sid, "update": {
                "sessionUpdate": "usage_update", "used": 230,
                "_meta": {"antigravity": {"turnUsage": {
                    "inputTokens": 150, "outputTokens": 30, "cachedReadTokens": 50, "cachedWriteTokens": 0, "totalTokens": 230}}},
            }}})
            send({"id": rid, "result": {"stopReason": "end_turn"}})
        else:
            # Turn 2 resets turnUsage: 40 input + 10 cached + 10 output = 60
            send({"method": "session/update", "params": {"sessionId": sid, "update": {
                "sessionUpdate": "usage_update", "used": 60,
                "_meta": {"antigravity": {"turnUsage": {
                    "inputTokens": 40, "outputTokens": 10, "cachedReadTokens": 10, "cachedWriteTokens": 0, "totalTokens": 60}}},
            }}})
            send({"id": rid, "result": {"stopReason": "end_turn"}})
'''


def test_agy_acp_config_permissions_and_multiturn_usage(tmp_path, monkeypatch):
    program = tmp_path / "bin" / "agy"
    program.parent.mkdir()
    program.write_text(FAKE_AGY)
    program.chmod(0o755)
    calls_file = tmp_path / "calls.jsonl"
    monkeypatch.setenv("FAKE_AGY_CALLS", str(calls_file))

    run = tmp_path / "run"
    (run / "agents").mkdir(parents=True)
    db = sqlite3.connect(run / "events.db", isolation_level=None)
    db.execute("create table events (id integer primary key, ts real, agent text, type text, data text)")
    spec = {
        "id": "me", "model": "gemini-4-hydrogen", "effort": "low", "cwd": None,
        "adapter": "agy", "command": [str(program), "acp"], "budget_tokens": 100000,
    }
    agent = agent_for(spec)(spec, run, db, ["me", "you"])
    assert type(agent) is Agent
    agent.grants = {"write": [], "network": False}

    async def go():
        await agent.open()
        try:
            await agent.prompt("turn 1")
            after_one = (agent.tokens, dict(agent.usage))
            await agent.prompt("turn 2")
            after_two = (agent.tokens, dict(agent.usage))
            return after_one, after_two
        finally:
            await agent.close()

    after_one, after_two = asyncio.run(go())
    # Turn 1: prompt=150+50=200, completion=30, cached=50 -> total 230
    assert after_one == (230, {"prompt_tokens": 200, "completion_tokens": 30, "cached_tokens": 50})
    # Turn 2 adds: prompt=40+10=50, completion=10, cached=10 -> total 290
    assert after_two == (290, {"prompt_tokens": 250, "completion_tokens": 40, "cached_tokens": 60})

    calls = [json.loads(line) for line in calls_file.read_text().splitlines()]
    assert calls[0]["mcpServers"] == ["swarm"]
    assert calls[0]["TMPDIR"].endswith("/homes/me/tmp")
    set_configs = [c["set_config"] for c in calls if "set_config" in c]
    assert set_configs == [
        {"sessionId": "agy-sess-1", "configId": "model", "value": "gemini-4-hydrogen"},
        {"sessionId": "agy-sess-1", "configId": "thought_level", "value": "low"},
        {"sessionId": "agy-sess-1", "configId": "mode", "value": "default"},
    ]
    perm_mcp = next(c["perm_mcp"] for c in calls if "perm_mcp" in c)
    perm_curl = next(c["perm_curl"] for c in calls if "perm_curl" in c)
    assert perm_mcp == {"outcome": {"outcome": "selected", "optionId": "allow"}}
    assert perm_curl == {"outcome": {"outcome": "selected", "optionId": "deny"}}
