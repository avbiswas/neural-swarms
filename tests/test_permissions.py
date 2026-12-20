import asyncio
import json
import sys
from pathlib import Path

import pytest

from neural_swarms.permissions import choose, decide, respond
from neural_swarms.sandbox import write_roots
from neural_swarms.swarm import Agent, open_db

FAKE = Path(__file__).parent / "fake_acp_agent.py"
OPTIONS = [
    {"optionId": "yes-forever", "name": "Always", "kind": "allow_always"},
    {"optionId": "nope", "name": "No", "kind": "reject_once"},
    {"optionId": "go", "name": "Yes", "kind": "allow_once"},
]


@pytest.fixture
def world(tmp_path):
    run = tmp_path / "run"
    (run / "shared" / "notes").mkdir(parents=True)
    (run / "shared" / "other").mkdir()
    (run / "agents" / "me").mkdir(parents=True)
    project = tmp_path / "project"
    project.mkdir()
    (tmp_path / "outside").mkdir()
    return run, project, tmp_path


def roots(world, write=(), project=True):
    run, proj, _ = world
    return write_roots(run, "me", list(write), proj if project else None)


def call(kind, path=None, **extra):
    c = {"title": "t", "kind": kind, **extra}
    if path:
        c["locations"] = [{"path": str(path)}]
    return c


def ok(*args):
    return decide(*args)[0]


@pytest.mark.parametrize("kind", ["read", "search", "think"])
def test_reads_allowed_anywhere(world, kind):
    assert ok(call(kind, "/etc/passwd"), world[0], roots(world), False)


@pytest.mark.parametrize("kind", [None, "other", "switch_mode", "bogus"])
def test_unknown_kinds_denied(world, kind):
    c = {"title": "Mystery"}
    if kind:
        c["kind"] = kind
    assert not ok(c, world[0], roots(world), True)


def test_edit_inside_own_folder_and_shared(world):
    run, project, tmp = world
    r = roots(world, ["notes"])
    assert ok(call("edit", run / "agents" / "me" / "a.txt"), run, r, False)
    assert ok(call("edit", run / "agents" / "me" / ".outbox" / "m.json"), run, r, False)
    assert ok(call("edit", run / "shared" / "notes" / "x.md"), run, r, False)
    assert not ok(call("edit", run / "shared" / "other" / "x.md"), run, r, False)  # not granted
    assert not ok(call("edit", run / "agents" / "you" / "x.md"), run, r, False)


def test_edit_outside_and_dotdot(world):
    run, project, tmp = world
    r = roots(world, ["notes"], project=False)
    assert not ok(call("edit", tmp / "outside" / "x"), run, r, True)
    assert not ok(call("edit", "../../outside/x"), run / "agents" / "me", r, True)
    assert not ok(call("edit", run / "shared" / "notes" / ".." / "other" / "x"), run, r, True)
    assert ok(call("edit", "sub/../x.txt"), run / "agents" / "me", r, True)  # relative to cwd, stays inside


def test_project_only_with_grant(world):
    run, project, _ = world
    assert not ok(call("edit", project / "a.py"), project, roots(world, [], project=False), True)
    assert ok(call("edit", project / "a.py"), project, roots(world, ["project"]), False)
    assert ok(call("edit", "a.py"), project, roots(world, ["project"]), False)  # relative to the cwd


def test_symlink_escape_denied(world):
    run, project, tmp = world
    mine = run / "agents" / "me"
    (mine / "link").symlink_to(tmp / "outside")
    (mine / "filelink").symlink_to(tmp / "outside" / "f")
    r = roots(world)
    assert not ok(call("edit", mine / "link" / "x"), mine, r, False)
    assert not ok(call("edit", "filelink"), mine, r, False)
    (mine / "inner").mkdir()
    assert ok(call("edit", "inner/x"), mine, r, False)


def test_git_stays_readonly(world):
    run, project, _ = world
    assert not ok(call("edit", project / ".git" / "config"), project, roots(world, ["project"]), False)


def test_missing_paths_deny(world):
    run, _, _ = world
    r = roots(world)
    for c in [call("edit"), call("delete"), call("move"), {"kind": "edit", "locations": [{}]},
              {"kind": "edit", "locations": [{"path": ""}]}, {"kind": "edit", "rawInput": {"content": "x"}},
              {"kind": "edit", "rawInput": {"path": 5}}, {"kind": "edit", "rawInput": {"command": "/tmp/x"}}]:
        assert not ok(c, run, r, True), c


def test_raw_input_paths(world):
    run, _, tmp = world
    mine = run / "agents" / "me"
    r = roots(world)
    assert ok({"kind": "edit", "rawInput": {"file_path": str(mine / "a")}}, mine, r, False)
    assert not ok({"kind": "edit", "rawInput": {"file_path": str(tmp / "outside" / "a")}}, mine, r, False)
    # the location is fine but the input names another file: every path counts
    both = {"kind": "edit", "locations": [{"path": str(mine / "a")}], "rawInput": {"filePath": str(tmp / "x")}}
    assert not ok(both, mine, r, False)


def test_move_covers_source_and_destination(world):
    run, _, tmp = world
    mine = run / "agents" / "me"
    r = roots(world)
    inside = {"kind": "move", "rawInput": {"source": str(mine / "a"), "destination": str(mine / "b")}}
    assert ok(inside, mine, r, False)
    out = {"kind": "move", "rawInput": {"source": str(mine / "a"), "destination": str(tmp / "outside" / "b")}}
    assert not ok(out, mine, r, False)
    src = {"kind": "move", "rawInput": {"source": str(tmp / "outside" / "a"), "destination": str(mine / "b")}}
    assert not ok(src, mine, r, False)
    two = {"kind": "move", "locations": [{"path": str(mine / "a")}, {"path": str(tmp / "outside" / "b")}]}
    assert not ok(two, mine, r, False)
    assert not ok({"kind": "delete", "locations": [{"path": str(mine / "a")}, {"path": "/etc/hosts"}]}, mine, r, False)


def test_claude_style_edit_without_kind(world):
    run, _, tmp = world
    mine = run / "agents" / "me"
    raw = {"file_path": str(mine / "a.txt"), "old_string": "a", "new_string": "b"}
    assert ok({"title": "Edit", "rawInput": raw}, mine, roots(world), False)
    raw["file_path"] = str(tmp / "outside" / "a.txt")
    assert not ok({"title": "Edit", "rawInput": raw}, mine, roots(world), False)


@pytest.mark.parametrize("command", [
    "ls -la", "python3 -m pytest -q tests", "git status && git diff", "echo hi > out.txt", "grep -r foo .",
    "cat requests.txt", "make build", "cargo test", "git commit -m 'curl is a tool'".replace("curl", "x")])
def test_local_commands_without_network(world, command):
    assert ok({"kind": "execute", "rawInput": {"command": command}}, world[0], roots(world), False)


@pytest.mark.parametrize("command", [
    "curl https://example.com", "wget x", "cd x && curl -s y", "ls | nc host 1", "ssh me@host", "scp a b:c",
    "/usr/bin/curl x", "git clone x", "git push", "git -C d fetch", "pip install requests", "npm install left-pad",
    "uv add rich", "npx foo", "ping -c1 host", "dig example.com", "echo `curl x`", "$(wget x)",
    "python3 -c 'import urllib.request; urllib.request.urlopen(\"x\")'", "python -c 'import socket'",
    "node -e \"require('http').get('x')\"", "cat < /dev/tcp/1.2.3.4/80", "echo hi; telnet h", "go get x",
    "open http://example.com"])
def test_network_commands_denied_without_network(world, command):
    assert not ok({"kind": "execute", "rawInput": {"command": command}}, world[0], roots(world), False)
    assert ok({"kind": "execute", "rawInput": {"command": command}}, world[0], roots(world), True)


def test_execute_command_forms(world):
    r = roots(world)
    cwd = world[0]
    assert not ok({"kind": "execute"}, cwd, r, False)  # nothing to inspect
    assert not ok({"kind": "execute", "rawInput": {}}, cwd, r, False)
    assert not ok({"kind": "execute", "rawInput": {"command": ["curl", "x"]}}, cwd, r, False)  # argv list
    assert ok({"kind": "execute", "rawInput": {"command": ["ls", "-l"]}}, cwd, r, False)
    assert not ok({"kind": "execute", "rawInput": {"cmd": "wget x"}}, cwd, r, False)
    assert ok({"kind": "execute"}, cwd, r, True)  # with network no inspection is needed


def test_fetch_needs_network(world):
    assert not ok({"kind": "fetch", "rawInput": {"url": "https://x"}}, world[0], roots(world), False)
    assert ok({"kind": "fetch", "rawInput": {"url": "https://x"}}, world[0], roots(world), True)


@pytest.mark.parametrize("title", ["send_message", "mcp__swarm__send_message", "spawn_agent",
                                   "mcp__swarm__spawn_agent", "Tool: swarm/send_message"])
def test_swarm_tools_allowed(world, title):
    for kind in ("other", None):
        c = {"title": title, **({"kind": kind} if kind else {})}
        assert ok(c, world[0], roots(world), False), title


@pytest.mark.parametrize("title", ["delete_everything", "mcp__other__send_message", "send_message_to_the_moon",
                                   "mcp__swarm__shell", "", "Run send_message"])
def test_other_tools_denied(world, title):
    assert not ok({"title": title, "kind": "other"}, world[0], roots(world), True)


def test_swarm_title_cannot_unlock_real_kinds(world):
    # a title that says send_message doesn't make an edit outside the roots fine
    c = {"title": "send_message", "kind": "edit", "locations": [{"path": "/etc/hosts"}]}
    assert not ok(c, world[0], roots(world), True)


def test_params_or_tool_call_both_work(world):
    c = call("read", "/x")
    assert decide({"toolCall": c, "options": []}, "/", [], False) == decide(c, "/", [], False)


# ---- choosing the option

def test_choose_by_kind_not_id_or_position():
    assert choose(OPTIONS, True) == "go"
    assert choose(OPTIONS, False) == "nope"
    assert choose(list(reversed(OPTIONS)), True) == "go"
    assert choose([{"optionId": "allow_once", "kind": "allow_always"}, {"optionId": "reject_once", "kind": "reject_once"}],
                  True) is None


def test_never_always_options():
    always = [{"optionId": "a", "kind": "allow_always"}, {"optionId": "r", "kind": "reject_always"}]
    assert choose(always, True) is None
    assert choose(always, False) is None
    assert choose(None, True) is None
    assert choose([{"kind": "allow_once"}], True) is None  # no id to answer with


def test_respond_selects_or_cancels(world):
    run = world[0]
    read = {"options": OPTIONS, "toolCall": call("read", "/x")}
    result, what = respond(read, run, [], False)
    assert result == {"outcome": {"outcome": "selected", "optionId": "go"}}
    assert what["decision"] == "allow" and what["option"] == "go" and what["kind"] == "read" and what["reason"]
    other = {"options": OPTIONS, "toolCall": {"title": "x", "kind": "other"}}
    result, what = respond(other, run, [], False)
    assert result == {"outcome": {"outcome": "selected", "optionId": "nope"}}
    assert what["decision"] == "deny"
    only_always = {"options": [OPTIONS[0]], "toolCall": call("read", "/x")}
    result, what = respond(only_always, run, [], False)
    assert result == {"outcome": {"outcome": "cancelled"}}
    assert what["decision"] == "deny" and what["outcome"] == "cancelled" and "cancelled" in what["reason"]
    result, _ = respond({"options": [OPTIONS[0]], "toolCall": {"kind": "other"}}, run, [], False)
    assert result == {"outcome": {"outcome": "cancelled"}}


# ---- a fake ACP agent talking to the real Agent

def run_fake(tmp_path, requests, grants, cwd=None):
    run = tmp_path / "run"
    (run / "shared" / "notes").mkdir(parents=True, exist_ok=True)
    run.joinpath("requests.json").write_text(json.dumps(requests))
    answers = run / "answers.json"
    db_path = run / "events.db"
    import sqlite3
    db = sqlite3.connect(db_path, isolation_level=None)
    db.execute("create table events (id integer primary key, ts real, agent text, type text, data text)")
    spec = {"id": "me", "model": "m", "cwd": cwd, "command": []}
    agent = Agent(spec, run, db, ["me"])
    agent.grants = grants

    async def go():
        agent.proc = await asyncio.create_subprocess_exec(
            sys.executable, str(FAKE), str(run / "requests.json"), str(answers),
            cwd=agent.cwd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=agent.stderr)
        agent.reader = asyncio.create_task(agent.read())
        await agent.request("initialize", {"protocolVersion": 1})
        await agent.request("session/new", {"cwd": str(agent.cwd), "mcpServers": []})
        await asyncio.wait_for(agent.request("session/prompt", {"sessionId": "s1", "prompt": []}), 20)
        agent.proc.stdin.close()
        await agent.proc.wait()

    asyncio.run(go())
    events = [json.loads(d) for (d,) in db.execute("select data from events where type='permission' order by id")]
    return json.loads(answers.read_text()), events, run


def test_fake_agent_end_to_end(tmp_path):
    run = tmp_path / "run"
    mine = run / "agents" / "me"
    shared = run / "shared" / "notes"
    requests = [
        {"options": OPTIONS, "toolCall": {"toolCallId": "1", "title": "Read f", "kind": "read"}},
        {"options": OPTIONS, "toolCall": {"toolCallId": "2", "title": "Edit", "kind": "edit",
                                          "locations": [{"path": str(shared / "a.md")}]}},
        {"options": OPTIONS, "toolCall": {"toolCallId": "3", "title": "Edit", "kind": "edit",
                                          "locations": [{"path": str(tmp_path / "evil.md")}]}},
        {"options": OPTIONS, "toolCall": {"toolCallId": "4", "title": "`curl x`", "kind": "execute",
                                          "rawInput": {"command": "curl x"}}},
        {"options": OPTIONS, "toolCall": {"toolCallId": "5", "title": "mcp__swarm__send_message", "kind": "other"}},
        {"options": [OPTIONS[0]], "toolCall": {"toolCallId": "6", "title": "Read", "kind": "read"}},
        {"options": OPTIONS, "toolCall": {"toolCallId": "7", "title": "Mystery"}},
    ]
    answers, events, _ = run_fake(tmp_path, requests, {"send": [], "write": ["notes"], "network": False})
    picked = [a["outcome"].get("optionId", a["outcome"]["outcome"]) for a in answers]
    assert picked == ["go", "go", "nope", "nope", "go", "cancelled", "nope"]
    assert [e["decision"] for e in events] == ["allow", "allow", "deny", "deny", "allow", "deny", "deny"]
    assert events[2]["title"] == "Edit" and events[2]["kind"] == "edit" and "outside" in events[2]["reason"]
    assert events[3]["option"] == "nope" and events[5]["outcome"] == "cancelled"
    assert all(e["reason"] for e in events)


def test_fake_agent_with_network_and_project(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    requests = [
        {"options": OPTIONS, "toolCall": {"title": "`curl x`", "kind": "execute", "rawInput": {"command": "curl x"}}},
        {"options": OPTIONS, "toolCall": {"title": "Fetch", "kind": "fetch"}},
        {"options": OPTIONS, "toolCall": {"title": "Edit", "kind": "edit", "locations": [{"path": "src/a.py"}]}},
    ]
    answers, events, _ = run_fake(tmp_path, requests, {"send": [], "write": ["project"], "network": True},
                                  cwd=str(project))
    assert [e["decision"] for e in events] == ["allow", "allow", "allow"]
    assert [a["outcome"]["optionId"] for a in answers] == ["go", "go", "go"]


def test_environment_tools_allowed(world):
    run = world[0]
    guess = {"title": "mcp__game__guess", "rawInput": {"query": "50"}}  # Claude: no kind, and it looks like a fetch
    assert decide(guess, run, [], False, "game")[0]
    assert decide({"title": "mcp__game__guess", "kind": "other"}, run, [], False, "game")[0]
    assert not decide(guess, run, [], False)[0]  # no such environment
    for title, kind in (("mcp__other__guess", "other"), ("mcp__game__guess; curl x", None), ("mcp__game__guess", "edit")):
        assert not decide({"title": title, "kind": kind}, run, [], False, "game")[0]


def test_agy_permission_payloads(world):
    run, _, tmp = world
    r = roots(world, ["notes"])
    # agy run_command uses PascalCase CommandLine
    assert ok({"name": "run_command", "kind": "execute", "title": "echo hi",
               "rawInput": {"CommandLine": "echo hi"}}, run, r, False)
    assert not ok({"name": "run_command", "kind": "execute", "title": "curl x",
                   "rawInput": {"CommandLine": "curl https://example.com"}}, run, r, False)
    assert ok({"name": "run_command", "kind": "execute", "title": "curl x",
               "rawInput": {"CommandLine": "curl https://example.com"}}, run, r, True)
    # agy write_file uses PascalCase Path
    assert ok({"name": "write_file", "kind": "edit", "title": "File a.txt",
               "rawInput": {"Path": str(run / "shared" / "notes" / "a.txt"), "Content": "hi"}}, run, r, False)
    assert not ok({"name": "write_file", "kind": "edit", "title": "File evil.txt",
                   "rawInput": {"Path": str(tmp / "outside" / "evil.txt"), "Content": "hi"}}, run, r, False)
    # agy MCP tool calls arrive as call_mcp_tool with kind="execute"
    assert ok({"name": "call_mcp_tool", "kind": "execute", "title": "MCP Tool send_message",
               "rawInput": {"ServerName": "swarm", "ToolName": "send_message", "Arguments": {"to": "you", "text": "hi"}}},
              run, r, False)
    assert ok({"name": "call_mcp_tool", "kind": "execute", "title": "MCP Tool spawn_agent",
               "rawInput": {"ServerName": "swarm", "ToolName": "spawn_agent", "Arguments": {}}}, run, r, False)
    assert ok({"name": "call_mcp_tool", "kind": "execute", "title": "MCP Tool guess",
               "rawInput": {"ServerName": "game", "ToolName": "guess", "Arguments": {}}}, run, r, False, "game")
    assert not ok({"name": "call_mcp_tool", "kind": "execute", "title": "MCP Tool bad",
                   "rawInput": {"ServerName": "other", "ToolName": "send_message", "Arguments": {}}}, run, r, False, "game")
    assert not ok({"name": "call_mcp_tool", "kind": "execute", "title": "MCP Tool bad",
                   "rawInput": {"ServerName": "swarm", "ToolName": "other_tool", "Arguments": {}}}, run, r, False)
