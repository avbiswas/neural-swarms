"""Hermes Agent over ACP: session settings, Hermes' edit cards, cumulative usage."""

from neural_swarms import permissions
from neural_swarms.config import load
from neural_swarms.sandbox import adapter, session_settings

CONFIG_OPTIONS = [
    {"id": "edit_approval_policy", "category": "mode", "options": [
        {"value": "ask"}, {"value": "workspace_session"}, {"value": "session"}]},
    {"id": "model", "category": "model", "options": [
        {"value": "nous:deepseek/deepseek-v4.1-flash-1214"}, {"value": "opencode-go:deepseek-v4.1-flash"},
        {"value": "opencode-go:kimi-k3"}]},
    {"id": "reasoning_effort", "category": "thought_level", "options": [
        {"value": "low"}, {"value": "medium"}, {"value": "high"}]},
]


def test_hermes_is_known_and_allowed():
    assert adapter(["hermes-acp"]) == "hermes-acp"
    load("x.yaml", text="name: t\ngoal: g\nagents:\n"
         "  - {id: a, command: [hermes-acp], model: 'opencode-go:deepseek-v4.1-flash', budget_tokens: 10, prompt: hi}\n"
         "  - {id: b, command: [agy, acp], model: gemini-4-hydrogen, budget_tokens: 10, prompt: hi}\n")


def test_session_settings_for_hermes():
    session = {"sessionId": "s1", "configOptions": CONFIG_OPTIONS}
    calls = session_settings("hermes-acp", session, "opencode-go:deepseek-v4.1-flash", effort="high")
    assert calls == [
        ("session/set_config_option", {"sessionId": "s1", "configId": "model", "value": "opencode-go:deepseek-v4.1-flash"}),
        ("session/set_config_option", {"sessionId": "s1", "configId": "reasoning_effort", "value": "high"}),
        ("session/set_config_option", {"sessionId": "s1", "configId": "edit_approval_policy", "value": "ask"}),
    ]


def test_hermes_bare_model_name_is_resolved_when_unique():
    session = {"sessionId": "s1", "configOptions": CONFIG_OPTIONS}
    calls = session_settings("hermes-acp", session, "kimi-k3")
    assert calls[0][1]["value"] == "opencode-go:kimi-k3"


def test_hermes_edit_card_paths_are_read_from_arguments(tmp_path):
    inside = tmp_path / "out.txt"
    call = {"toolCall": {
        "toolCallId": "edit-approval-1", "kind": "edit", "title": f"Approve edit: {inside}",
        "rawInput": {"tool": "write_file", "arguments": {"path": str(inside), "content": "hi"}},
    }}
    assert permissions.decide(call, tmp_path, [tmp_path], True)[0] is True
    call["toolCall"]["rawInput"]["arguments"]["path"] = str(tmp_path.parent / "elsewhere.txt")
    allowed, why = permissions.decide(call, tmp_path, [tmp_path], True)
    assert allowed is False and "outside" in why


FAKE_HERMES = r'''#!/usr/bin/env python3
import json, sys
config = [
    {"id": "model", "category": "model", "options": [{"value": "opencode-go:deepseek-v4.1-flash"}]},
    {"id": "edit_approval_policy", "category": "mode", "options": [{"value": "ask"}, {"value": "session"}]},
    {"id": "reasoning_effort", "category": "thought_level", "options": [{"value": "high"}]},
]
turn = 0
def send(m):
    print(json.dumps({"jsonrpc": "2.0", **m}), flush=True)
for raw in sys.stdin:
    m = json.loads(raw)
    method, rid = m.get("method"), m.get("id")
    if method == "initialize":
        send({"id": rid, "result": {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}}})
    elif method == "session/new":
        send({"id": rid, "result": {"sessionId": "hs-1", "configOptions": config}})
    elif method == "session/set_config_option":
        send({"id": rid, "result": {}})
    elif method == "session/prompt":
        turn += 1  # per-turn numbers, as Hermes reports them
        send({"id": rid, "result": {"stopReason": "end_turn", "usage": {
            "inputTokens": 100 * turn, "cachedReadTokens": 10 * turn, "outputTokens": 5 * turn,
            "totalTokens": 115 * turn}}})
'''


def test_hermes_turn_usage_adds_up(tmp_path, monkeypatch):
    import asyncio, sqlite3
    from neural_swarms.swarm import Agent

    program = tmp_path / "hermes-acp"
    program.write_text(FAKE_HERMES)
    program.chmod(0o755)
    run = tmp_path / "run"
    (run / "agents").mkdir(parents=True)
    db = sqlite3.connect(run / "events.db", isolation_level=None)
    db.execute("create table events (id integer primary key, ts real, agent text, type text, data text)")
    spec = {"id": "me", "model": "opencode-go:deepseek-v4.1-flash", "effort": "high", "cwd": None,
            "adapter": "hermes-acp", "command": [str(program)], "budget_tokens": 100000}
    agent = Agent(spec, run, db, ["me"])
    agent.grants = {"write": [], "network": True}

    async def go():
        await agent.open()
        try:
            await agent.prompt("one")
            first = (agent.tokens, dict(agent.usage))
            await agent.prompt("two")
            return first, (agent.tokens, dict(agent.usage))
        finally:
            await agent.close()

    first, second = asyncio.run(go())
    assert first == (115, {"prompt_tokens": 110, "completion_tokens": 5, "cached_tokens": 10})
    assert second == (345, {"prompt_tokens": 330, "completion_tokens": 15, "cached_tokens": 30})
