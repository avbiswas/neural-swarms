"""Shared message board: schema, validation, MCP tools, PostOffice wake rules, resume, and web API."""

import asyncio
import json
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from neural_swarms import config, permissions, swarm, validate, web

MAILBOX = Path(__file__).resolve().parent.parent / "neural_swarms" / "mailbox.py"

# Fake ACP agent that actually drives the swarm MCP mailbox (board_post / board_read) via stdin/stdout!
# Actions are driven by tokens in the prompt:
#   POST_PASSIVE:#ch:text      -> calls board_post(channel, text)
#   POST_MENTION:#ch:text      -> calls board_post(channel, text) (with @name in text)
#   POST_THREAD:#ch:id:text    -> calls board_post(channel, text, thread_id=id)
#   READ_UNREAD:#ch            -> calls board_read(channel, unread_only=True) and prints result
#   REPLY_THREAD               -> when woken by a board post [#N] in #ch, replies in that thread
FAKE_BOARD_ACP = r'''#!/usr/bin/env python3
import json, re, subprocess, sys

def send(msg):
    print(json.dumps({"jsonrpc": "2.0", **msg}), flush=True)

def say(sid, text):
    send({"method": "session/update", "params": {"sessionId": sid, "update": {
        "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text + "\n"}}}})

mcp = None
mcp_id = 0

def mcp_call(name, arguments):
    global mcp_id
    mcp_id += 1
    mcp.stdin.write(json.dumps({"jsonrpc": "2.0", "id": mcp_id, "method": "tools/call",
                                "params": {"name": name, "arguments": arguments}}) + "\n")
    mcp.stdin.flush()
    resp = json.loads(mcp.stdout.readline())
    return resp["result"]["content"][0]["text"]

turn = 0
for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        send({"id": msg["id"], "result": {"protocolVersion": 1}})
    elif method == "session/new":
        srv = next(s for s in msg["params"]["mcpServers"] if s["name"] == "swarm")
        mcp = subprocess.Popen([srv["command"], *srv["args"]], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        mcp.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}}) + "\n")
        mcp.stdin.flush()
        mcp.stdout.readline()
        send({"id": msg["id"], "result": {"sessionId": "s1"}})
    elif method == "session/prompt":
        turn += 1
        text = msg["params"]["prompt"][0]["text"]
        if turn == 1:
            for m in re.finditer(r"POST:([a-z0-9-]+):([^\n]+)", text):
                res = mcp_call("board_post", {"channel": m.group(1), "text": m.group(2).strip()})
                say("s1", "POSTED: " + res)
            for m in re.finditer(r"POST_THREAD:([a-z0-9-]+):(\d+):([^\n]+)", text):
                res = mcp_call("board_post", {"channel": m.group(1), "thread_id": int(m.group(2)), "text": m.group(3).strip()})
                say("s1", "THREAD_POSTED: " + res)
            if "SLEEP_WAIT" in text:
                import time as _t
                _t.sleep(0.5)
        if "REPLY_THREAD" in text and turn >= 1:
            m = re.search(r"\[#(\d+)\]\s+#([a-z0-9-]+)\s+from\s+", text)
            if m and f"replied-{m.group(1)}" not in text:
                pid, ch = int(m.group(1)), m.group(2)
                res = mcp_call("board_post", {"channel": ch, "thread_id": pid, "text": f"got it on thread {pid}"})
                say("s1", "REPLIED: " + res)
        if "READ_UNREAD" in text and (turn > 1 or "READ_NOW" in text):
            res = mcp_call("board_read", {"unread_only": True})
            say("s1", "UNREAD_READ: " + res.replace("\n", " | "))
        if "Unread on message board:" in text:
            say("s1", "SAW_DIGEST")
        say("s1", f"turn {turn} ok")
        send({"id": msg["id"], "result": {"stopReason": "end_turn"}})
'''


def make_script(tmp_path, name, source):
    p = tmp_path / "bin" / name
    p.parent.mkdir(exist_ok=True)
    p.write_text(source)
    p.chmod(0o755)
    return str(p)


def setup_board_run(tmp_path, monkeypatch, run_id, agents, channels, grants, start=None):
    runs = tmp_path / "runs"
    run = runs / run_id
    (run / "agents").mkdir(parents=True)
    for ch in channels:
        ch_dir = run / "board" / ch
        ch_dir.mkdir(parents=True, exist_ok=True)
        (ch_dir / "posts.json").write_text("[]")
    monkeypatch.setattr(swarm, "RUNS", runs)
    monkeypatch.setattr(web, "RUNS", runs)
    spec = {
        "name": run_id,
        "goal": "test message board",
        "swarm": {"channels": channels, "shared": []},
        "agents": agents,
        "grants": grants,
        "start": start if start is not None else [a["id"] for a in agents],
        "budget_tokens": 200000,
    }
    (run / "swarm.json").write_text(json.dumps(spec))
    return run, spec


def events(run, kind=None):
    db = sqlite3.connect(run / "events.db")
    try:
        q = "select agent, type, data from events" + (" where type = ?" if kind else "") + " order by id"
        return [(a, t, json.loads(d)) for a, t, d in db.execute(q, (kind,) if kind else ()).fetchall()]
    finally:
        db.close()


# ---- 1. Schema, validation & permissions

def test_schema_and_validation_channels(monkeypatch):
    monkeypatch.setattr(validate, "COMMANDS", ["python3"])
    yaml_ok = """
name: board-ok
goal: collaborate over channels
policies:
  lead: {send: [], channels: ["*"], subscribe: [bugs]}
  worker: {send: [], channels: [general, bugs]}
swarm:
  channels: [general, bugs]
  start: [lead]
agents:
  - id: lead
    command: [python3]
    model: m
    budget_tokens: 10000
    policies: [lead]
    prompt: coordinate
  - id: worker
    command: [python3]
    model: m
    budget_tokens: 10000
    policies: [worker]
    prompt: work
"""
    cfg = config.load("-", yaml_ok)
    assert validate.validate(cfg, config.Caps()) == []
    g = config.grants(cfg)
    assert g["lead"]["channels"] == ["general", "bugs"]
    assert g["lead"]["subscribe"] == ["bugs"]
    assert g["worker"]["channels"] == ["general", "bugs"]
    assert g["worker"]["subscribe"] == []

    # Unknown channel + duplicate channel fail validation
    bad = yaml_ok.replace("  channels: [general, bugs]", "  channels: [general, general]", 1).replace(
        "subscribe: [bugs]", "subscribe: [nope]"
    )
    bad_cfg = config.load("-", bad)
    errs = validate.validate(bad_cfg, config.Caps())
    assert any("listed 2 times" in e for e in errs)
    assert any("subscribe names 'nope'" in e for e in errs)


def test_permissions_allow_board_tools():
    assert permissions.decide({"name": "call_mcp_tool", "rawInput": {"ServerName": "swarm", "ToolName": "board_post"}}, ".", [], False)[0]
    assert permissions.decide({"name": "call_mcp_tool", "rawInput": {"ServerName": "swarm", "ToolName": "board_read"}}, ".", [], False)[0]
    assert permissions.decide({"title": "mcp__swarm__board_post"}, ".", [], False)[0]
    assert permissions.decide({"title": "mcp__swarm__board_read"}, ".", [], False)[0]


def test_hiding_exposes_only_allowed_channels(tmp_path):
    run = tmp_path / "run1"
    _, readable = swarm.hiding(run, "a", {"read": [], "channels": ["general"]}, private=True)
    assert (run.resolve() / "board" / "general") in readable
    assert (run.resolve() / "board" / "secret") not in readable


# ---- 2. Mailbox MCP tools unit test

def test_mailbox_board_tools_and_cursor(tmp_path):
    board = tmp_path / "board"
    (board / "general").mkdir(parents=True)
    (board / "general" / "posts.json").write_text(json.dumps([
        {"id": 1, "ts": 100.0, "channel": "general", "author": "alice", "thread_id": None, "text": "hello", "mentions": []},
        {"id": 2, "ts": 101.0, "channel": "general", "author": "bob", "thread_id": 1, "text": "hi back", "mentions": []},
    ]))
    outbox = tmp_path / "agents" / "alice" / ".outbox"
    outbox.mkdir(parents=True)
    status = tmp_path / "status.json"
    status.write_text("{}")

    proc = subprocess.Popen(
        [sys.executable, str(MAILBOX), "--me", "alice", "--outbox", str(outbox), "--team", "alice,bob",
         "--status", str(status), "--board", str(board), "--channels", "general"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    def rpc(i, method, params=None):
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params or {}}) + "\n")
        proc.stdin.flush()
        return json.loads(proc.stdout.readline())["result"]

    try:
        rpc(1, "initialize")
        names = [t["name"] for t in rpc(2, "tools/list")["tools"]]
        assert "board_post" in names and "board_read" in names

        r1 = rpc(3, "tools/call", {"name": "board_read", "arguments": {"channel": "general", "unread_only": True}})
        assert "[#1] alice: hello" in r1["content"][0]["text"]
        assert "[#2] bob (re [#1]): hi back" in r1["content"][0]["text"]

        # Second unread_only read sees nothing new
        r2 = rpc(4, "tools/call", {"name": "board_read", "arguments": {"channel": "general", "unread_only": True}})
        assert "no unread posts" in r2["content"][0]["text"]

        # Forbidden channel rejected
        r3 = rpc(5, "tools/call", {"name": "board_post", "arguments": {"channel": "secret", "text": "oops"}})
        assert r3["isError"] is True

        # Valid post writes outbox envelope with extracted @bob mention
        r4 = rpc(6, "tools/call", {"name": "board_post", "arguments": {"channel": "general", "text": "hey @bob check this"}})
        assert r4["isError"] is False
        envelopes = [json.loads(p.read_text()) for p in outbox.glob("*.json")]
        assert len(envelopes) == 1
        assert envelopes[0]["board_post"] is True
        assert envelopes[0]["mentions"] == ["bob"]
    finally:
        proc.terminate()
        proc.wait(timeout=5)


# ---- 3. End-to-end PostOffice wake rules (passive vs @mention vs thread vs subscribe)

def test_passive_post_keeps_dormant_asleep_while_mention_and_thread_wake(tmp_path, monkeypatch):
    acp = make_script(tmp_path, "fake-board-acp", FAKE_BOARD_ACP)
    run, _ = setup_board_run(
        tmp_path, monkeypatch, "board-wake",
        agents=[
            {"id": "alice", "command": [sys.executable, acp], "model": "m", "budget_tokens": 50000,
             "prompt": "POST:findings:dead end on approach A\nPOST:general:hey @bob check findings"},
            {"id": "bob", "command": [sys.executable, acp], "model": "m", "budget_tokens": 50000,
             "prompt": "REPLY_THREAD\nREAD_UNREAD\nREAD_NOW"},
            {"id": "carol", "command": [sys.executable, acp], "model": "m", "budget_tokens": 50000,
             "prompt": "stays asleep"},
        ],
        channels=["general", "findings"],
        grants={
            "alice": {"send": ["bob", "carol"], "write": [], "channels": ["general", "findings"], "subscribe": []},
            "bob": {"send": ["alice", "carol"], "write": [], "channels": ["general", "findings"], "subscribe": []},
            "carol": {"send": ["alice", "bob"], "write": [], "channels": ["general", "findings"], "subscribe": []},
        },
        start=["alice"],
    )
    monkeypatch.setattr(swarm, "prices", lambda models: {})
    asyncio.run(asyncio.wait_for(swarm.run_swarm("board-wake"), 15))

    posts = swarm.read_board_posts("board-wake")["posts"]
    assert len(posts) == 3
    assert posts[0]["channel"] == "findings" and posts[0]["author"] == "alice"
    assert posts[1]["channel"] == "general" and posts[1]["mentions"] == ["bob"]
    assert posts[2]["channel"] == "general" and posts[2]["author"] == "bob" and posts[2]["thread_id"] == posts[1]["id"]

    # Carol was never mentioned or subscribed -> stayed dormant ($0)!
    done = {a: d for a, _, d in events(run, "agent_done")}
    assert done["carol"]["stop"] == "never started"
    assert done["carol"]["turns"] == 0
    # Bob woke on @bob, saw the passive unread digest for #findings, read it, and replied in thread -> waking alice!
    assert done["bob"]["turns"] == 1
    assert done["alice"]["turns"] == 2
    bob_texts = [d["text"] for a, _, d in events(run, "text") if a == "bob"]
    assert any("SAW_DIGEST" in t for t in bob_texts)
    assert any("dead end on approach A" in t for t in bob_texts)


def test_subscribe_channel_wakes_subscriber_and_web_api_posts(tmp_path, monkeypatch):
    acp = make_script(tmp_path, "fake-board-acp", FAKE_BOARD_ACP)
    run, _ = setup_board_run(
        tmp_path, monkeypatch, "board-sub",
        agents=[
            {"id": "dev", "command": [sys.executable, acp], "model": "m", "budget_tokens": 50000,
             "prompt": "SLEEP_WAIT\nPOST:bugs:null pointer in cache"},
            {"id": "triager", "command": [sys.executable, acp], "model": "m", "budget_tokens": 50000,
             "prompt": "READ_UNREAD"},
        ],
        channels=["bugs", "general"],
        grants={
            "dev": {"send": ["triager"], "write": [], "channels": ["bugs", "general"], "subscribe": []},
            "triager": {"send": ["dev"], "write": [], "channels": ["bugs", "general"], "subscribe": ["bugs"]},
        },
        start=["dev"],
    )
    monkeypatch.setattr(swarm, "prices", lambda models: {})

    server = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    try:
        async def go():
            runner = asyncio.create_task(swarm.run_swarm("board-sub"))
            # Wait for run_start, then post from the web API as human
            deadline = time.time() + 10
            while time.time() < deadline:
                if (run / "events.db").exists():
                    break
                await asyncio.sleep(0.05)
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/runs/board-sub/board",
                data=json.dumps({"channel": "general", "text": "human note @triager check this"}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                assert resp.status == 200
                assert json.loads(resp.read())["ok"] is True
            await asyncio.wait_for(runner, 15)

        asyncio.run(go())

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/runs/board-sub/board", timeout=5) as resp:
            board_data = json.loads(resp.read())
        assert board_data["channels"] == ["bugs", "general"]
        assert any(p["channel"] == "bugs" and p["author"] == "dev" for p in board_data["posts"])
        assert any(p["channel"] == "general" and p["author"] == "user" for p in board_data["posts"])

        done = {a: d for a, _, d in events(run, "agent_done")}
        assert done["triager"]["turns"] >= 1
    finally:
        server.shutdown()
        server.server_close()
