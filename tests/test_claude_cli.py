"""The `claude` CLI as a swarm agent: the mailbox's approve tool, and ClaudeAgent against a fake claude."""

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from neural_swarms import sandbox
from neural_swarms.swarm import HERE, ClaudeAgent, agent_for

# ---------------------------------------------------------------- approve, in the mailbox


def mailbox(tmp_path, *extra):
    folder = tmp_path / "agents" / "me"
    folder.mkdir(parents=True)
    return subprocess.Popen(
        [sys.executable, str(HERE / "mailbox.py"), "--me", "me", "--outbox", str(folder / ".outbox"), "--team", "me,you",
         "--status", str(tmp_path / "status.json"), *extra],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True), folder


def rpc(proc, i, method, params=None):
    proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params or {}}) + "\n")
    proc.stdin.flush()
    return json.loads(proc.stdout.readline())["result"]


def ask(proc, i, tool_name, given):
    result = rpc(proc, i, "tools/call", {"name": "approve", "arguments": {"tool_name": tool_name, "input": given}})
    return json.loads(result["content"][0]["text"])


def test_approve_answers_from_the_grants(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    proc, folder = mailbox(tmp_path, "--roots", os.pathsep.join([str(tmp_path / "agents" / "me"), str(project)]),
                           "--cwd", str(project))
    try:
        assert "approve" in [t["name"] for t in rpc(proc, 1, "tools/list")["tools"]]
        inside = {"file_path": str(project / "a.py"), "content": "x"}
        assert ask(proc, 2, "Write", inside) == {"behavior": "allow", "updatedInput": inside}
        assert ask(proc, 3, "Edit", {"file_path": "b.py", "old_string": "a", "new_string": "b"})["behavior"] == "allow"
        outside = ask(proc, 4, "Write", {"file_path": str(tmp_path / "elsewhere.py"), "content": "x"})
        assert outside["behavior"] == "deny" and "outside" in outside["message"]
        assert ask(proc, 5, "Edit", {"file_path": "../escape.py", "old_string": "a", "new_string": "b"})["behavior"] == "deny"
        assert ask(proc, 6, "Bash", {"command": "python3 -m unittest"})["behavior"] == "allow"
        assert ask(proc, 7, "Bash", {"command": "curl https://example.com"})["behavior"] == "deny"  # no network grant
        assert ask(proc, 8, "WebFetch", {"url": "https://example.com", "prompt": "x"})["behavior"] == "deny"
        assert ask(proc, 9, "SomethingNew", {"thing": 1})["behavior"] == "deny"
    finally:
        proc.kill()
    logged = [json.loads(line) for line in (folder / ".permissions.jsonl").read_text().splitlines()]
    assert [d["decision"] for d in logged] == ["allow", "allow", "deny", "deny", "allow", "deny", "deny", "deny"]
    assert logged[0]["title"] == "Write" and logged[0]["kind"] == "edit" and logged[0]["reason"]


def test_approve_with_network(tmp_path):
    proc, _ = mailbox(tmp_path, "--roots", str(tmp_path), "--network")
    try:
        assert ask(proc, 1, "Bash", {"command": "curl https://example.com"})["behavior"] == "allow"
        assert ask(proc, 2, "WebFetch", {"url": "https://example.com", "prompt": "x"})["behavior"] == "allow"
    finally:
        proc.kill()


def test_no_approve_tool_for_other_agents(tmp_path):
    proc, _ = mailbox(tmp_path)
    try:
        assert "approve" not in [t["name"] for t in rpc(proc, 1, "tools/list")["tools"]]
    finally:
        proc.kill()


# ---------------------------------------------------------------- ClaudeAgent, against a fake claude

# Speaks claude -p's stream-json: reads one user message, prints a turn's events, then a result.
# A call's content blocks come as separate events repeating its usage (counted once).
FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json, os, sys
calls = os.environ["FAKE_CALLS"]
message = json.loads(sys.stdin.readline())
with open(calls, "a") as log:
    log.write(json.dumps({"args": sys.argv[1:], "message": message, "env": {k: os.environ.get(k) for k in (
        "ANTHROPIC_API_KEY", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "TMPDIR", "CLAUDE_CODE_TMPDIR", "HOME",
        "CLAUDE_CODE_OAUTH_TOKEN")}}) + "\n")
def out(event): print(json.dumps(event), flush=True)
usage = {"input_tokens": 3, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 1000, "output_tokens": 7}
if os.environ.get("FAKE_MODE") == "crash":
    sys.exit(3)
out({"type": "system", "subtype": "init"})
out({"type": "assistant", "message": {"id": "m1", "usage": usage, "content": [{"type": "text", "text": "Looking.\nOn it."}]}})
out({"type": "assistant", "message": {"id": "m1", "usage": usage, "content": [
    {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}]}})
out({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "a.py", "is_error": False}]}})
out({"type": "assistant", "message": {"id": "m2", "usage": dict(usage, output_tokens=3), "content": [{"type": "text", "text": "Done."}]}})
if os.environ.get("FAKE_MODE") == "error":
    out({"type": "result", "subtype": "error_during_execution", "is_error": True, "result": "it broke", "total_cost_usd": 0.01})
else:
    out({"type": "result", "subtype": "success", "is_error": False, "result": "Done.", "total_cost_usd": 0.25})
sys.stdin.read()  # until the harness closes stdin
'''


def make_agent(tmp_path, monkeypatch, mode="ok", spec=None):
    program = tmp_path / "bin" / "claude"
    program.parent.mkdir()
    program.write_text(FAKE_CLAUDE)
    program.chmod(0o755)
    monkeypatch.setenv("FAKE_CALLS", str(tmp_path / "calls.jsonl"))
    monkeypatch.setenv("FAKE_MODE", mode)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-reach-claude")
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat-subscription")
    monkeypatch.setenv("CLAUDECODE", "1")
    run = tmp_path / "run"
    (run / "agents").mkdir(parents=True)
    db = sqlite3.connect(run / "events.db", isolation_level=None)
    db.execute("create table events (id integer primary key, ts real, agent text, type text, data text)")
    spec = {"id": "me", "model": "sonnet", "effort": "low", "cwd": None, "adapter": "claude",
            "command": [str(program)], "budget_tokens": 100000, **(spec or {})}
    agent = agent_for(spec)(spec, run, db, ["me", "you"])
    agent.grants = {"write": [], "network": False}
    return agent, db, tmp_path / "calls.jsonl"


def events(db, kind):
    return [json.loads(d) for (d,) in db.execute("select data from events where type = ? order by id", (kind,))]


def test_turns_start_then_resume_the_session(tmp_path, monkeypatch):
    agent, db, calls = make_agent(tmp_path, monkeypatch)
    assert isinstance(agent, ClaudeAgent)

    async def go():
        await agent.open()
        first = await agent.prompt("hello")
        second = await agent.prompt("again")
        return first, second

    first, second = asyncio.run(go())
    assert first == second == {"stopReason": "end_turn"}
    seen = [json.loads(line) for line in calls.read_text().splitlines()]
    one, two = seen[0]["args"], seen[1]["args"]
    assert one[one.index("--session-id") + 1] == agent.session and "--resume" not in one
    assert two[two.index("--resume") + 1] == agent.session and "--session-id" not in two
    assert seen[0]["message"] == {"type": "user", "message": {"role": "user", "content": "hello"}, "parent_tool_use_id": None}
    for flag, value in [("--model", "sonnet"), ("--effort", "low"), ("--permission-mode", "default"),
                        ("--permission-prompt-tool", "mcp__swarm__approve"), ("--setting-sources", "project,local"),
                        ("--input-format", "stream-json"), ("--output-format", "stream-json")]:
        assert one[one.index(flag) + 1] == value
    servers = json.loads(one[one.index("--mcp-config") + 1])["mcpServers"]
    assert "--roots" in servers["swarm"]["args"] and "--strict-mcp-config" in one
    # your subscription: no API key, nothing of the Claude Code session the harness was started from
    env = seen[0]["env"]
    assert env["ANTHROPIC_API_KEY"] is None and env["CLAUDECODE"] is None and env["CLAUDE_CODE_ENTRYPOINT"] is None
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat-subscription"  # a headless login gets through
    home = sandbox.home(agent.run, "me")
    assert env["TMPDIR"] == env["CLAUDE_CODE_TMPDIR"] == str(home / "tmp") and env["HOME"] == os.environ["HOME"]


def test_environment_tools_need_no_asking(tmp_path, monkeypatch):
    agent, _, calls = make_agent(tmp_path, monkeypatch)
    agent.world = "game"

    async def go():
        await agent.open()
        await agent.prompt("play")

    asyncio.run(go())
    args = json.loads(calls.read_text().splitlines()[0])["args"]
    assert "mcp__game" in args[args.index("--allowedTools") + 1].split(",")


def test_events_usage_and_cost(tmp_path, monkeypatch):
    agent, db, _ = make_agent(tmp_path, monkeypatch)
    checked = []
    agent.on_tokens = lambda: checked.append(agent.tokens)

    async def go():
        await agent.open()
        await agent.prompt("hello")

    asyncio.run(go())
    assert [e["text"] for e in events(db, "text")] == ["Looking.", "On it.", "Done."]
    assert events(db, "tool_call")[0] | {} == {"call": "t1", "title": "Bash", "kind": None, "input": {"command": "ls"}}
    assert events(db, "tool_result") == [{"call": "t1", "status": "completed", "output": "a.py"}]
    # m1 counted once although two events carry it; m2 once
    assert agent.usage == {"prompt_tokens": 2206, "completion_tokens": 10, "cached_tokens": 2000}
    assert agent.tokens == 2216 and checked == [1110, 2216]  # the budget is checked on every model call
    assert agent.cost == pytest.approx(0.25)


def test_permission_decisions_are_logged(tmp_path, monkeypatch):
    agent, db, _ = make_agent(tmp_path, monkeypatch)

    async def go():
        await agent.open()
        # what the mailbox's approve writes, as it would during the turn
        (agent.folder / ".permissions.jsonl").write_text(json.dumps(
            {"title": "Write", "kind": "edit", "decision": "deny", "reason": "outside", "input": {"file_path": "/x"}}) + "\n")
        await agent.prompt("hello")

    asyncio.run(go())
    assert events(db, "permission") == [{"title": "Write", "kind": "edit", "decision": "deny", "reason": "outside"}]


@pytest.mark.parametrize("mode, error", [("error", "it broke"), ("crash", "without finishing the turn")])
def test_a_failed_turn_raises(tmp_path, monkeypatch, mode, error):
    agent, _, _ = make_agent(tmp_path, monkeypatch, mode)

    async def go():
        await agent.open()
        await agent.prompt("hello")

    with pytest.raises(RuntimeError, match=error):
        asyncio.run(go())


def test_cancel_stops_a_running_turn(tmp_path, monkeypatch):
    agent, _, _ = make_agent(tmp_path, monkeypatch)
    program = Path(agent.spec["command"][0])
    program.write_text("#!/usr/bin/env python3\nimport sys, time\nsys.stdin.readline()\ntime.sleep(60)\n")

    async def go():
        await agent.open()
        turn = asyncio.create_task(agent.prompt("hello"))
        await asyncio.sleep(0.5)
        agent.cancel()
        await asyncio.wait_for(turn, 10)

    with pytest.raises(RuntimeError, match="without finishing"):
        asyncio.run(go())


def test_the_sandbox_lets_claude_write_its_own_files(tmp_path):
    text = sandbox.profile([tmp_path / "project"], tmp_path / "home", also=sandbox.CLAUDE_PATHS, files=sandbox.CLAUDE_FILES)
    assert f'(subpath "{Path.home() / ".claude"}")' in text
    assert "claude-cli-nodejs" in text and r'\.claude\.json(\..*)?$' in text
    assert f'(subpath "{Path.home()}")' not in text  # not the rest of your home
