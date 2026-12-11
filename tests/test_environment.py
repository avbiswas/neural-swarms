"""A swarm's environment: one MCP server for the run, reached through each agent's relay (envlink.py)."""

import asyncio
import json
import sqlite3
import sys
from types import SimpleNamespace

import pytest

from neural_swarms.config import SwarmConfig
from neural_swarms.swarm import HERE, World

# A stand-in world: one tool that says who called it, and a message to the caller each call.
FAKE = """
import json, sys
for line in sys.stdin:
    m = json.loads(line)
    if "id" not in m:
        if m.get("method") == "swarm/stopped":
            print(json.dumps({"jsonrpc": "2.0", "method": "swarm/send",
                              "params": {"to": "observer", "text": "stopped " + m["params"]["agent"]}}), flush=True)
        continue
    p = m.get("params") or {}
    me = (p.get("_meta") or {}).get("swarm/caller")
    if m["method"] == "initialize":
        r = {"serverInfo": {"name": "fake"}, "capabilities": {"tools": {}}}
    elif m["method"] == "tools/list":
        r = {"tools": [{"name": "whoami", "inputSchema": {"type": "object"}}]}
    else:
        print(json.dumps({"jsonrpc": "2.0", "method": "swarm/send", "params": {"to": me, "text": "hi " + me}}), flush=True)
        r = {"content": [{"type": "text", "text": "you are " + str(me)}]}
    print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": r}), flush=True)
"""


def db():
    conn = sqlite3.connect(":memory:")
    conn.execute("create table events (id integer primary key, ts real, agent text, type text, data text)")
    return conn


async def ask(relay, i, method, params):
    relay.stdin.write((json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params}) + "\n").encode())
    await relay.stdin.drain()
    return json.loads(await asyncio.wait_for(relay.stdout.readline(), 10))


@pytest.fixture
def run(tmp_path):
    (tmp_path / "logs").mkdir()
    script = tmp_path / "world.py"
    script.write_text(FAKE)
    return tmp_path, script


def test_calls_go_through_tagged_with_the_caller(run, monkeypatch):
    folder, script = run
    monkeypatch.setattr("neural_swarms.swarm.log", lambda *a, **k: None)
    agent = SimpleNamespace(id="alice", relay=folder / "agents" / "alice" / ".environment")
    got = []

    async def go():
        world = World({"name": "fake", "command": [sys.executable, str(script)]}, folder, db(),
                      lambda to, text: got.append((to, text)))
        await world.open(["alice"], lambda: [agent])
        relay = await asyncio.create_subprocess_exec(
            sys.executable, str(HERE / "envlink.py"), "--name", "fake", "--dir", str(agent.relay),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        assert (await ask(relay, 1, "initialize", {}))["result"]["serverInfo"]["name"] == "fake"
        tools = await ask(relay, 2, "tools/list", {})
        # An agent can't pass itself off as someone else: the harness sets the caller.
        call = await ask(relay, 3, "tools/call", {"name": "whoami", "_meta": {"swarm/caller": "bob"}})
        world.notify("swarm/stopped", {"agent": "alice"})
        await asyncio.sleep(0.3)
        relay.stdin.close()
        await relay.wait()
        await world.close()
        return tools, call

    tools, call = asyncio.run(go())
    assert [t["name"] for t in tools["result"]["tools"]] == ["whoami"]
    assert call["result"]["content"][0]["text"] == "you are alice"
    assert ("alice", "hi alice") in got  # the world messaged an agent
    assert ("observer", "stopped alice") in got  # and heard that an agent stopped
    assert not list((agent.relay / "out").glob("*")) and not list((agent.relay / "in").glob("*"))


def test_an_environment_needs_its_own_name():
    agents = [{"id": i, "command": ["neuralcode", "--acp"], "model": "m", "budget_tokens": 10, "prompt": "p"}
              for i in ("market", "bob")]
    with pytest.raises(ValueError, match="both called market"):
        SwarmConfig(name="x", goal="g", agents=agents, environment={"name": "market", "command": ["python3", "m.py"]})
    SwarmConfig(name="x", goal="g", agents=[agents[1], {**agents[1], "id": "carol"}],
                environment={"name": "market", "command": ["python3", "m.py"]})
