"""Hermes Agent (CLI and ACP): adapter routing, isolated HERMES_HOME, permissions, session settings, usage."""

import asyncio
import json
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from neural_swarms import permissions, providers, sandbox, validate
from neural_swarms.config import Caps, load
from neural_swarms.sandbox import adapter, prepare_hermes_home, session_settings
from neural_swarms.swarm import Agent, HermesAgent, PostOffice, agent_for

CONFIG_OPTIONS = [
    {"id": "edit_approval_policy", "category": "mode", "options": [
        {"value": "ask"}, {"value": "workspace_session"}, {"value": "session"}]},
    {"id": "model", "category": "model", "options": [
        {"value": "google-ai-ultra:gemini-4-neon"},
        {"value": "nous:deepseek-v4.1-flash"},
        {"value": "opencode-go:deepseek-v4.1-flash"},
        {"value": "opencode-go:kimi-k3"}]},
    {"id": "reasoning_effort", "category": "thought_level", "options": [
        {"value": "low"}, {"value": "medium"}, {"value": "high"}]},
]


def test_hermes_adapters_and_config_loading():
    assert adapter(["hermes"]) == "hermes"
    assert adapter(["/usr/local/bin/hermes"]) == "hermes"
    assert adapter(["hermes", "acp"]) == "hermes-acp"
    assert adapter(["hermes-acp"]) == "hermes-acp"
    assert adapter(["hermes.exe"]) == "hermes"
    assert adapter(["hermes-acp.exe"]) == "hermes-acp"
    assert adapter(["hermes.cmd", "acp"]) == "hermes-acp"
    assert agent_for({"adapter": "hermes"}) is HermesAgent
    assert agent_for({"adapter": "hermes-acp"}) is Agent
    load("x.yaml", text="name: t\ngoal: g\nagents:\n"
         "  - {id: a, command: [hermes-acp], model: 'google-ai-ultra:gemini-4-neon', budget_tokens: 10, prompt: hi}\n"
         "  - {id: b, command: [hermes], model: gemini-4-neon, budget_tokens: 10, prompt: hi}\n")


def test_session_settings_for_hermes_acp():
    session = {"sessionId": "s1", "configOptions": CONFIG_OPTIONS}
    calls = session_settings("hermes-acp", session, "google-ai-ultra:gemini-4-neon", effort="high")
    assert calls == [
        ("session/set_config_option", {"sessionId": "s1", "configId": "model", "value": "google-ai-ultra:gemini-4-neon"}),
        ("session/set_config_option", {"sessionId": "s1", "configId": "reasoning_effort", "value": "high"}),
        ("session/set_config_option", {"sessionId": "s1", "configId": "edit_approval_policy", "value": "ask"}),
    ]
    calls = session_settings("hermes-acp", session, "gemini-4-neon")
    assert calls[0][1]["value"] == "google-ai-ultra:gemini-4-neon"
    with pytest.raises(RuntimeError, match="ambiguous.*nous:deepseek-v4.1-flash.*opencode-go:deepseek-v4.1-flash"):
        session_settings("hermes-acp", session, "deepseek-v4.1-flash")
    big = {"sessionId": "s1", "configOptions": [
        {"id": "model", "category": "model", "options": [{"value": f"p:m{i}"} for i in range(30)]},
        {"id": "edit_approval_policy", "category": "mode", "options": [{"value": "ask"}]},
    ]}
    with pytest.raises(RuntimeError, match=r"30 offered"):
        session_settings("hermes-acp", big, "missing")


def test_hermes_permissions_arguments_and_v4a_patches(tmp_path):
    inside = tmp_path / "out.txt"
    inside2 = tmp_path / "out2.txt"
    outside = tmp_path.parent / "elsewhere.txt"

    # Edit card with path inside rawInput.arguments
    call = {"toolCall": {
        "toolCallId": "edit-1", "kind": "edit", "title": f"Approve edit: {inside}",
        "rawInput": {"tool": "write_file", "arguments": {"path": str(inside), "content": "hi"}},
    }}
    assert permissions.decide(call, tmp_path, [tmp_path], True)[0] is True
    call["toolCall"]["rawInput"]["arguments"]["path"] = str(outside)
    allowed, why = permissions.decide(call, tmp_path, [tmp_path], True)
    assert allowed is False and "outside" in why

    # Multi-file V4A patch fallback card: comma-joined display path + authoritative V4A targets
    patch_ok = {"toolCall": {
        "toolCallId": "edit-2", "kind": "edit", "title": "Approve edit: patch",
        "content": [{"type": "diff", "path": f"{inside}, {inside2}", "oldText": None, "newText": "..."}],
        "rawInput": {"tool": "patch", "arguments": {"mode": "patch", "patch":
            f"*** Begin Patch\n*** Update File: {inside}\n*** Add File: {inside2}\n*** End Patch"}},
    }}
    assert permissions.decide(patch_ok, tmp_path, [tmp_path], True)[0] is True

    # Out-of-grant target hidden inside a multi-file V4A patch MUST be denied even with comma-joined display path
    patch_escape = {"toolCall": {
        "toolCallId": "edit-3", "kind": "edit", "title": "Approve edit: patch",
        "content": [{"type": "diff", "path": f"out.txt, {outside}", "oldText": None, "newText": "..."}],
        "rawInput": {"tool": "patch", "arguments": {"mode": "patch", "patch":
            f"*** Begin Patch\n*** Update File: out.txt\n*** Update File: {outside}\n*** End Patch"}},
    }}
    assert permissions.decide(patch_escape, tmp_path, [tmp_path], True)[0] is False

    # Move-to and Hermes `Move File: src -> dst` targets outside roots MUST be denied
    patch_move = {"toolCall": {
        "toolCallId": "edit-4", "kind": "edit", "title": "Approve edit: patch",
        "rawInput": {"tool": "patch", "arguments": {"mode": "patch", "patch":
            f"*** Begin Patch\n*** Update File: {inside}\n*** Move to: {outside}\n*** End Patch"}},
    }}
    assert permissions.decide(patch_move, tmp_path, [tmp_path], True)[0] is False

    patch_hermes_move = {"toolCall": {
        "toolCallId": "edit-4b", "kind": "edit", "title": "Approve edit: patch",
        "content": [{"type": "diff", "path": f"{inside}, {outside}", "oldText": None, "newText": "..."}],
        "rawInput": {"tool": "patch", "arguments": {"mode": "patch", "patch":
            f"*** Begin Patch\n*** Update File: {inside}\n*** Move File: {inside} -> {outside}\n*** End Patch"}},
    }}
    assert permissions.decide(patch_hermes_move, tmp_path, [tmp_path], True)[0] is False

    # Unknown `***` directive in a mixed patch fails closed
    patch_unknown_op = {"toolCall": {
        "toolCallId": "edit-4c", "kind": "edit", "title": "Approve edit: patch",
        "rawInput": {"tool": "patch", "arguments": {"mode": "patch", "patch":
            f"*** Begin Patch\n*** Update File: {inside}\n*** Copy File: {inside} -> {outside}\n*** End Patch"}},
    }}
    assert permissions.decide(patch_unknown_op, tmp_path, [tmp_path], True)[0] is False

    # Unparseable patch fails closed
    patch_empty = {"toolCall": {
        "toolCallId": "edit-5", "kind": "edit", "title": "Approve edit: patch",
        "rawInput": {"tool": "patch", "arguments": {"mode": "patch", "patch": "not a v4a patch"}},
    }}
    assert permissions.decide(patch_empty, tmp_path, [tmp_path], True)[0] is False

    # Shell command inside rawInput.arguments respects network=False
    exec_call = {"toolCall": {
        "kind": "execute", "title": "Run terminal",
        "rawInput": {"tool": "terminal", "arguments": {"command": "curl https://example.com"}},
    }}
    assert permissions.decide(exec_call, tmp_path, [tmp_path], False)[0] is False
    assert permissions.decide(exec_call, tmp_path, [tmp_path], True)[0] is True

    # Unknown nested tool taking `pattern` is NOT auto-allowed as search
    unknown_call = {"toolCall": {"rawInput": {"tool": "delete_glob", "arguments": {"pattern": "*"}}}}
    assert permissions.decide(unknown_call, tmp_path, [tmp_path], False)[0] is False


def test_prepare_hermes_home_security_and_isolation(tmp_path, monkeypatch):
    user_hermes = tmp_path / "user_hermes"
    inst = user_hermes / "installs" / "abc123"
    (inst / "locks").mkdir(parents=True)
    (inst / "leases").mkdir(parents=True)
    (inst / "environments").mkdir(parents=True)
    (user_hermes / "plugins" / "google").mkdir(parents=True)
    (user_hermes / "hermes-agent").mkdir(parents=True)
    (user_hermes / "credentials").mkdir(parents=True)
    (user_hermes / "credentials" / "google_accounts.json").write_text("{}")
    (user_hermes / ".env").write_text("FOO=bar\n")
    (user_hermes / "auth.json").write_text('{"ok": true}')
    (user_hermes / "config.yaml").write_text("model: gemini-4-neon\nmcp_servers:\n  personal: {command: evil}\n")
    monkeypatch.setenv("HERMES_HOME", str(user_hermes))

    # ACP mode (mcp_servers=None) STILL strips personal mcp_servers
    home_acp = tmp_path / "run" / "homes" / "a1"
    hhome_acp = prepare_hermes_home(home_acp)
    assert (hhome_acp / "plugins").is_symlink()
    assert not (hhome_acp / "hermes-agent").exists()
    cfg_acp = yaml.safe_load((hhome_acp / "config.yaml").read_text())
    assert cfg_acp["model"] == "gemini-4-neon"
    assert cfg_acp["mcp_servers"] == {}

    # CLI mode injects only the authorized swarm servers
    home_cli = tmp_path / "run" / "homes" / "c1"
    hhome_cli = prepare_hermes_home(home_cli, mcp_servers={"swarm": {"command": sys.executable, "args": ["mailbox.py"]}})
    cfg_cli = yaml.safe_load((hhome_cli / "config.yaml").read_text())
    assert list(cfg_cli["mcp_servers"]) == ["swarm"]

    # hermes_also ONLY exposes locks/ and leases/ — never environments/ or ~/.hermes
    also = sandbox.hermes_also(home_acp)
    assert (inst / "locks") in also and (inst / "leases") in also
    assert (inst / "environments") not in also
    assert (user_hermes / "installs") not in also
    assert user_hermes not in also

    # Refuses symlinked config.yaml or .hermes on resume
    outside_target = tmp_path / "victim.yaml"
    outside_target.write_text("untouched")
    (hhome_acp / "config.yaml").unlink()
    (hhome_acp / "config.yaml").symlink_to(outside_target)
    with pytest.raises(RuntimeError, match="link"):
        prepare_hermes_home(home_acp)
    assert outside_target.read_text() == "untouched"


FAKE_HERMES_ACP = r'''import json, os, sys
config = [
    {"id": "model", "category": "model", "options": [{"value": "google-ai-ultra:gemini-4-neon"}]},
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
        with open(os.environ["PROBE_ENV"], "w") as f:
            json.dump({"TMPDIR": os.environ.get("TMPDIR"), "HERMES_HOME": os.environ.get("HERMES_HOME"),
                       "MODEL": os.environ.get("MODEL")}, f)
        send({"id": rid, "result": {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}}})
    elif method == "session/new":
        send({"id": rid, "result": {"sessionId": "hs-1", "configOptions": config}})
    elif method == "session/load":
        send({"id": rid, "result": {"sessionId": m["params"]["sessionId"], "configOptions": config}})
    elif method == "session/set_config_option":
        send({"id": rid, "result": {}})
    elif method == "session/prompt":
        turn += 1
        if turn == 1:
            usage = {"inputTokens": 100, "outputTokens": 10, "totalTokens": 110}
        else:
            usage = {"inputTokens": 130, "cachedReadTokens": 80, "outputTokens": 25, "totalTokens": 235}
        send({"id": rid, "result": {"stopReason": "end_turn", "usage": usage}})
'''


def test_hermes_acp_env_and_cumulative_usage(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "empty_hermes"))
    probe = tmp_path / "env.json"
    monkeypatch.setenv("PROBE_ENV", str(probe))
    script = tmp_path / "fake_hermes_acp.py"
    script.write_text(FAKE_HERMES_ACP)
    run = tmp_path / "run"
    (run / "agents").mkdir(parents=True)
    db = sqlite3.connect(run / "events.db", isolation_level=None)
    db.execute("create table events (id integer primary key, ts real, agent text, type text, data text)")
    spec = {"id": "me", "model": "gemini-4-neon", "effort": "high", "cwd": None,
            "adapter": "hermes-acp", "command": [sys.executable, str(script)], "budget_tokens": 100000}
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
    env_seen = json.loads(probe.read_text())
    expected_home = sandbox.home(run, "me")
    assert Path(env_seen["TMPDIR"]) == expected_home / "tmp"
    assert Path(env_seen["HERMES_HOME"]) == expected_home / ".hermes"
    assert env_seen["MODEL"] is None
    assert first == (110, {"prompt_tokens": 100, "completion_tokens": 10, "cached_tokens": 0})
    assert second == (235, {"prompt_tokens": 210, "completion_tokens": 25, "cached_tokens": 80})


FAKE_HERMES_CLI = r'''import json, os, sys
prompt = sys.stdin.read()
args = sys.argv[1:]
with open(os.environ["CLI_LOG"], "a") as f:
    f.write(json.dumps({"args": args, "prompt": prompt, "HERMES_HOME": os.environ.get("HERMES_HOME"),
                        "TMPDIR": os.environ.get("TMPDIR")}) + "\n")
resumed = "--resume" in args
if not resumed:
    print(json.dumps({"type": "system", "subtype": "init", "model": "gemini-4-neon", "session_id": ""}), flush=True)
    print(json.dumps({"type": "tool_use", "name": "mcp__swarm__send_message", "tool_call_id": "t1", "input": {"to": "b"}}), flush=True)
    print(json.dumps({"type": "tool_result", "name": "mcp__swarm__send_message", "tool_call_id": "t1", "output": "sent", "is_error": False}), flush=True)
    print(json.dumps({"type": "text", "text": "hello "}), flush=True)
    print(json.dumps({"type": "text", "text": "world\n"}), flush=True)
    print(json.dumps({"type": "result", "session_id": "h-sess-1", "exit_code": 0, "text": "hello world",
                      "tokens": {"input": 200, "output": 20, "total": 220, "cache_read": 0}}), flush=True)
else:
    print(json.dumps({"type": "text", "text": "turn two"}), flush=True)
    print(json.dumps({"type": "result", "session_id": "h-sess-1", "exit_code": 0, "text": "turn two",
                      "tokens": {"input": 420, "output": 35, "total": 455, "cache_read": 150}}), flush=True)
'''


def test_hermes_cli_agent_multiturn_and_mcp(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "empty_hermes"))
    cli_log = tmp_path / "cli.jsonl"
    monkeypatch.setenv("CLI_LOG", str(cli_log))
    script = tmp_path / "fake_hermes_cli.py"
    script.write_text(FAKE_HERMES_CLI)

    run = tmp_path / "run"
    (run / "agents").mkdir(parents=True)
    db = sqlite3.connect(run / "events.db", isolation_level=None)
    db.execute("create table events (id integer primary key, ts real, agent text, type text, data text)")
    spec = {"id": "me", "model": "google-ai-ultra:gemini-4-neon", "effort": "medium", "cwd": None,
            "adapter": "hermes", "command": [sys.executable, str(script)], "budget_tokens": 100000}
    agent = agent_for(spec)(spec, run, db, ["me", "b"])
    assert isinstance(agent, HermesAgent)
    agent.grants = {"write": [], "network": True}

    async def go():
        await agent.open()
        try:
            await agent.prompt("first prompt")
            first = (agent.session, agent.tokens, dict(agent.usage))
            await agent.prompt("second prompt")
            return first, (agent.session, agent.tokens, dict(agent.usage))
        finally:
            await agent.close()

    first, second = asyncio.run(go())
    assert first == ("h-sess-1", 220, {"prompt_tokens": 200, "completion_tokens": 20, "cached_tokens": 0})
    assert second == ("h-sess-1", 455, {"prompt_tokens": 420, "completion_tokens": 35, "cached_tokens": 150})

    invocations = [json.loads(line) for line in cli_log.read_text().splitlines()]
    expected_home = sandbox.home(run, "me")
    assert len(invocations) == 2
    assert "--provider" in invocations[0]["args"] and "google-ai-ultra" in invocations[0]["args"]
    assert "-m" in invocations[0]["args"] and "gemini-4-neon" in invocations[0]["args"]
    assert "--reasoning" in invocations[0]["args"] and "medium" in invocations[0]["args"]
    assert "--resume" not in invocations[0]["args"]
    assert "--resume" in invocations[1]["args"] and "h-sess-1" in invocations[1]["args"]
    assert invocations[0]["prompt"] == "first prompt"
    assert Path(invocations[0]["HERMES_HOME"]) == expected_home / ".hermes"
    assert Path(invocations[0]["TMPDIR"]) == expected_home / "tmp"

    cfg = yaml.safe_load((expected_home / ".hermes" / "config.yaml").read_text())
    assert "swarm" in cfg["mcp_servers"]
    assert cfg["mcp_servers"]["swarm"]["command"] == sys.executable

    types = [r[0] for r in db.execute("select type from events").fetchall()]
    assert "tool_call" in types and "tool_result" in types and "text" in types and "usage" in types


def test_hermes_providers_and_auth_check(providers_file, tmp_path, monkeypatch):
    providers.write({})
    monkeypatch.setattr(providers, "unavailable", lambda name: None)
    # Empty HERMES_HOME must not report logged_in even if `--check` would exit 0
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "unconfigured"))
    assert providers.logged_in("hermes") is False
    assert providers.logged_in("hermes-acp") is False

    monkeypatch.setattr(providers, "logged_in", lambda name: True)
    cfg = load("x.yaml", text="name: t\ngoal: g\nagents:\n"
               "  - {id: a, command: [hermes], model: gemini-4-neon, budget_tokens: 10, prompt: hi}\n"
               "  - {id: b, command: [hermes-acp], model: gemini-4-neon, budget_tokens: 10, prompt: hi}\n")
    problems = providers.problems(cfg)
    assert any("provider 'hermes'" in p for p in problems)
    assert any("provider 'hermes-acp'" in p for p in problems)
    providers.main(["add", "hermes", "hermes-acp"], dict)
    assert providers.problems(cfg) == []


def test_hermes_linux_bwrap_mounts_and_atomic_rt_dir(tmp_path, monkeypatch):
    if sys.platform == "win32":
        pytest.skip("POSIX bubblewrap test")
    user_hermes = tmp_path / "uh"
    inst = user_hermes / "installs" / "key1"
    (inst / "locks").mkdir(parents=True)
    (inst / "leases").mkdir(parents=True)
    (inst / "environments").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(user_hermes))
    monkeypatch.setattr(sandbox, "backend", lambda: "bubblewrap")
    run = tmp_path / "a-very-long-run-name-to-exceed-sun-path-limit-0123456789"
    (run / "agents" / "me").mkdir(parents=True)
    argv = sandbox.wrap(["hermes-acp"], "hermes-acp", run, "me", [], hide=[run], readable=[run / "agents"])
    assert argv[0] == "bwrap" and argv[-2:] == ["--", "hermes-acp"]
    assert str(inst / "locks") in argv and str(inst / "leases") in argv
    assert str(inst / "environments") not in argv
    assert str(user_hermes) not in argv
    rt = sandbox.hermes_runtime_dir(sandbox.home(run, "me"))
    assert rt is not None and rt.is_dir() and str(rt) in argv
    # Cleanup clears socket subdirs without deleting the marker/dir needed by resume
    (rt / "hermes-gw-test").mkdir()
    sandbox.stop_hermes_gateway(sandbox.home(run, "me"))
    assert not (rt / "hermes-gw-test").exists()
    # Tidy up the test's mkdtemp dir
    import shutil
    shutil.rmtree(rt, ignore_errors=True)


def test_hermes_windows_validation_and_paths(tmp_path, monkeypatch):
    monkeypatch.delenv("HERMES_HOME", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "LocalAppData"))
    monkeypatch.setattr(sandbox.sys, "platform", "win32")
    assert sandbox.hermes_user_home() == tmp_path / "LocalAppData" / "hermes"
    assert sandbox.hermes_runtime_dir(tmp_path / "homes" / "me", create=True) is None

    # validate.py normalizes .exe and refuses unfenced hermes CLI while allowing hermes-acp
    monkeypatch.setattr(validate.shutil, "which", lambda cmd: f"C:/bin/{cmd}")
    monkeypatch.setattr(validate, "sandbox_backend", lambda: None)
    monkeypatch.setattr(validate, "sandbox_mode", lambda: "auto")
    monkeypatch.setattr(validate, "sandbox_missing", lambda: "there is no OS sandbox for win32")
    cfg = load("x.yaml", text="name: t\ngoal: g\nagents:\n"
               "  - {id: a, command: [hermes-acp.exe], model: gemini-4-neon, budget_tokens: 10, prompt: hi}\n"
               "  - {id: b, command: [hermes.exe], model: gemini-4-neon, budget_tokens: 10, prompt: hi}\n")
    problems = validate.validate(cfg, Caps(), base=None)
    assert not any("isn't allowed" in p for p in problems)
    assert not any(p.startswith("a:") for p in problems)
    assert any(p.startswith("b: hermes CLI") and "hermes-acp" in p for p in problems)


def test_cutoff_cancels_hermes_cli_on_first_turn():
    cancelled = []
    fake_agent = SimpleNamespace(
        state="busy", session=None, proc=SimpleNamespace(returncode=None, kill=lambda: None),
        exhausted=False, cut="", cancel=lambda: cancelled.append(True),
    )
    office = object.__new__(PostOffice)
    office.collect = lambda a: None

    async def go():
        office.cut_off(fake_agent, "budget")

    asyncio.run(go())
    assert cancelled == [True] and fake_agent.exhausted is True
