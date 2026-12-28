"""Steering messages: operator / god agent -> running agents (inbox, inline, interrupt, web API)."""

import asyncio
import json
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from neural_swarms import swarm, web

# Fake ACP agent:
# - On prompt 1: writes a marker file, optionally sleeps until cancelled (if "WAIT_CANCEL" in prompt)
#   or for a short delay, then finishes turn 1.
# - On any prompt containing "operator steering message": replies echoing the steered line.
FAKE_ACP = r'''#!/usr/bin/env python3
import json, select, sys, time
from pathlib import Path

def send(msg):
    print(json.dumps({"jsonrpc": "2.0", **msg}), flush=True)

def say(sid, text):
    send({"method": "session/update", "params": {"sessionId": sid, "update": {
        "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text + "\n"}}}})

turn = 0
for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        send({"id": msg["id"], "result": {"protocolVersion": 1}})
    elif method == "session/new":
        send({"id": msg["id"], "result": {"sessionId": "s1"}})
    elif method == "session/prompt":
        turn += 1
        text = msg["params"]["prompt"][0]["text"]
        if "WAIT_CANCEL" in text and turn == 1:
            say("s1", "working slowly")
            deadline = time.time() + 10
            cancelled = False
            while time.time() < deadline:
                ready, _, _ = select.select([sys.stdin], [], [], 0.05)
                if ready:
                    raw = sys.stdin.readline()
                    if not raw:
                        break
                    extra = json.loads(raw)
                    if extra.get("method") == "session/cancel":
                        cancelled = True
                        break
            send({"id": msg["id"], "result": {"stopReason": "cancelled" if cancelled else "end_turn"}})
        elif "SLOW_TURN" in text and turn == 1:
            say("s1", "turn 1 start")
            time.sleep(0.8)
            say("s1", "turn 1 done")
            send({"id": msg["id"], "result": {"stopReason": "end_turn"}})
        elif "operator steering message" in text:
            steered = [l.lstrip("│ ").strip() for l in text.splitlines() if l.startswith("│ ")]
            say("s1", "GOT STEER: " + " / ".join(steered))
            send({"id": msg["id"], "result": {"stopReason": "end_turn"}})
        else:
            say("s1", f"turn {turn} ok")
            send({"id": msg["id"], "result": {"stopReason": "end_turn"}})
'''

# Fake `claude` CLI speaking stream-json:
# - If FAKE_CLAUDE_MODE == "inline": after first message, emits a tool call, waits for a second
#   user message on stdin (the mid-turn steer!), answers it, then emits `result`.
# - If FAKE_CLAUDE_MODE == "interrupt": on turn 1 (--session-id) sleeps until SIGTERM; on turn 2
#   (--resume) answers the steering prompt and emits `result`.
FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json, os, select, sys, time

def out(event):
    print(json.dumps(event), flush=True)

mode = os.environ.get("FAKE_CLAUDE_MODE", "inline")
first = json.loads(sys.stdin.readline())
prompt = first["message"]["content"]
out({"type": "system", "subtype": "init"})

if mode == "interrupt" and "--resume" not in sys.argv:
    out({"type": "assistant", "message": {"id": "m1", "content": [{"type": "text", "text": "starting long work"}]}})
    time.sleep(30)
    sys.exit(0)

if mode == "inline":
    out({"type": "assistant", "message": {"id": "m1", "content": [
        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "sleep 1"}}]}})
    # Wait up to 8s for a mid-turn user message on stdin
    steered = None
    deadline = time.time() + 8
    while time.time() < deadline:
        ready, _, _ = select.select([sys.stdin], [], [], 0.05)
        if ready:
            raw = sys.stdin.readline()
            if raw:
                steered = json.loads(raw)["message"]["content"]
                break
    out({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok", "is_error": False}]}})
    reply = "INLINE ANSWER: " + (" | ".join(l[2:] for l in steered.splitlines() if l.startswith("│ ")) if steered else "none")
    out({"type": "assistant", "message": {"id": "m2", "content": [{"type": "text", "text": reply}]}})
    out({"type": "result", "subtype": "success", "is_error": False, "result": reply, "total_cost_usd": 0.01})
    sys.stdin.read()
else:
    lines = [l[2:] for l in prompt.splitlines() if l.startswith("│ ")]
    reply = "RESUMED ANSWER: " + (" | ".join(lines) if lines else prompt)
    out({"type": "assistant", "message": {"id": "m2", "content": [{"type": "text", "text": reply}]}})
    out({"type": "result", "subtype": "success", "is_error": False, "result": reply, "total_cost_usd": 0.01})
    sys.stdin.read()
'''


def setup_run(tmp_path, monkeypatch, run_id, agents, start=None):
    runs = tmp_path / "runs"
    run = runs / run_id
    (run / "agents").mkdir(parents=True)
    monkeypatch.setattr(swarm, "RUNS", runs)
    monkeypatch.setattr(web, "RUNS", runs)
    spec = {
        "name": run_id,
        "goal": "test steering",
        "agents": agents,
        "start": start if start is not None else [a["id"] for a in agents],
        "budget_tokens": 100000,
    }
    (run / "swarm.json").write_text(json.dumps(spec))
    return run, spec


def make_script(tmp_path, name, source):
    p = tmp_path / "bin" / name
    p.parent.mkdir(exist_ok=True)
    p.write_text(source)
    p.chmod(0o755)
    return str(p)


def events(run, kind=None):
    db = sqlite3.connect(run / "events.db")
    try:
        q = "select agent, type, data from events" + (" where type = ?" if kind else "") + " order by id"
        rows = db.execute(q, (kind,) if kind else ()).fetchall()
        return [(a, t, json.loads(d)) for a, t, d in rows]
    finally:
        db.close()


def test_inbox_steer_busy_acp_agent_and_wait_reply(tmp_path, monkeypatch):
    acp = make_script(tmp_path, "fake-acp", FAKE_ACP)
    run, _ = setup_run(tmp_path, monkeypatch, "steer-inbox", [
        {"id": "worker", "command": [sys.executable, acp], "model": "m", "budget_tokens": 50000, "prompt": "SLOW_TURN"},
    ])
    monkeypatch.setattr(swarm, "prices", lambda models: {})

    async def go():
        runner = asyncio.create_task(swarm.run_swarm("steer-inbox"))
        # Wait until worker is busy in turn 1
        deadline = time.time() + 10
        while time.time() < deadline:
            if (run / "status.json").exists():
                st = json.loads((run / "status.json").read_text())
                if st.get("worker", {}).get("state") == "busy":
                    break
            await asyncio.sleep(0.05)
        cid = swarm.send("steer-inbox", "worker", "use schema v2", sender="god")
        code, info = await asyncio.to_thread(swarm.wait_steer, "steer-inbox", cid, True, 15)
        await asyncio.wait_for(runner, 15)
        return code, info

    code, info = asyncio.run(go())
    assert code == 0
    assert info["state"] == "replied"
    assert info["mode"] == "inbox"
    assert info["agent"] == "worker"
    assert "GOT STEER: use schema v2" in info["reply"]
    steers = events(run, "steer")
    assert len(steers) == 1 and steers[0][0] == "worker" and steers[0][2]["sender"] == "god"


def test_steer_wakes_dormant_agent(tmp_path, monkeypatch):
    acp = make_script(tmp_path, "fake-acp", FAKE_ACP)
    run, _ = setup_run(tmp_path, monkeypatch, "steer-dormant", [
        {"id": "lead", "command": [sys.executable, acp], "model": "m", "budget_tokens": 50000, "prompt": "SLOW_TURN"},
        {"id": "sleeper", "command": [sys.executable, acp], "model": "m", "budget_tokens": 50000, "prompt": "ready"},
    ], start=["lead"])
    monkeypatch.setattr(swarm, "prices", lambda models: {})

    async def go():
        runner = asyncio.create_task(swarm.run_swarm("steer-dormant"))
        deadline = time.time() + 10
        while time.time() < deadline:
            if (run / "status.json").exists():
                st = json.loads((run / "status.json").read_text())
                if st.get("sleeper", {}).get("state") == "dormant":
                    break
            await asyncio.sleep(0.05)
        cid = swarm.send("steer-dormant", "sleeper", "wake up and check tests")
        code, info = await asyncio.to_thread(swarm.wait_steer, "steer-dormant", cid, True, 15)
        await asyncio.wait_for(runner, 15)
        return code, info

    code, info = asyncio.run(go())
    assert code == 0
    assert info["mode"] == "inbox"
    assert "GOT STEER: wake up and check tests" in info["reply"]


def test_inline_mid_turn_steer_claude_agent(tmp_path, monkeypatch):
    claude_bin = make_script(tmp_path, "claude", FAKE_CLAUDE)
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "inline")
    run, _ = setup_run(tmp_path, monkeypatch, "steer-inline", [
        {"id": "coder", "command": [claude_bin], "adapter": "claude", "model": "sonnet",
         "budget_tokens": 50000, "prompt": "do work"},
    ])
    monkeypatch.setattr(swarm, "prices", lambda models: {})

    async def go():
        runner = asyncio.create_task(swarm.run_swarm("steer-inline"))
        # Wait until tool_call appears so ClaudeAgent is definitely mid-turn and accepting stdin
        deadline = time.time() + 10
        while time.time() < deadline:
            if (run / "events.db").exists() and events(run, "tool_call"):
                break
            await asyncio.sleep(0.05)
        cid = swarm.send("steer-inline", "coder", "check edge case 42")
        code, info = await asyncio.to_thread(swarm.wait_steer, "steer-inline", cid, True, 15)
        await asyncio.wait_for(runner, 15)
        return code, info

    code, info = asyncio.run(go())
    assert code == 0
    assert info["state"] == "replied"
    assert info["mode"] == "inline"
    assert "INLINE ANSWER: check edge case 42" in info["reply"]
    # Handled in the same turn (only 1 turn_start)
    assert len(events(run, "turn_start")) == 1


def test_interrupt_steer_acp_cancels_and_resumes_without_failing(tmp_path, monkeypatch):
    acp = make_script(tmp_path, "fake-acp", FAKE_ACP)
    run, _ = setup_run(tmp_path, monkeypatch, "steer-int-acp", [
        {"id": "worker", "command": [sys.executable, acp], "model": "m", "budget_tokens": 50000, "prompt": "WAIT_CANCEL"},
    ])
    monkeypatch.setattr(swarm, "prices", lambda models: {})

    async def go():
        runner = asyncio.create_task(swarm.run_swarm("steer-int-acp"))
        deadline = time.time() + 10
        while time.time() < deadline:
            if (run / "events.db").exists() and events(run, "text"):
                break
            await asyncio.sleep(0.05)
        cid = swarm.send("steer-int-acp", "worker", "stop and answer now", interrupt=True)
        code, info = await asyncio.to_thread(swarm.wait_steer, "steer-int-acp", cid, True, 15)
        await asyncio.wait_for(runner, 15)
        return code, info

    code, info = asyncio.run(go())
    assert code == 0
    assert info["state"] == "replied"
    assert info["mode"] == "interrupt"
    assert "GOT STEER: stop and answer now" in info["reply"]
    assert not events(run, "agent_error")
    turn_ends = [d["stop"] for _, _, d in events(run, "turn_end")]
    assert turn_ends == ["interrupted", "end_turn"]


def test_interrupt_steer_claude_terminates_and_resumes_session(tmp_path, monkeypatch):
    claude_bin = make_script(tmp_path, "claude", FAKE_CLAUDE)
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "interrupt")
    run, _ = setup_run(tmp_path, monkeypatch, "steer-int-claude", [
        {"id": "coder", "command": [claude_bin], "adapter": "claude", "model": "sonnet",
         "budget_tokens": 50000, "prompt": "start"},
    ])
    monkeypatch.setattr(swarm, "prices", lambda models: {})

    async def go():
        runner = asyncio.create_task(swarm.run_swarm("steer-int-claude"))
        deadline = time.time() + 10
        while time.time() < deadline:
            if (run / "events.db").exists() and events(run, "text"):
                break
            await asyncio.sleep(0.05)
        cid = swarm.send("steer-int-claude", "coder", "pivot to plan B", interrupt=True)
        code, info = await asyncio.to_thread(swarm.wait_steer, "steer-int-claude", cid, True, 15)
        await asyncio.wait_for(runner, 15)
        return code, info

    code, info = asyncio.run(go())
    assert code == 0
    assert info["state"] == "replied"
    assert info["mode"] == "interrupt"
    assert "RESUMED ANSWER: pivot to plan B" in info["reply"]
    assert not events(run, "agent_error")
    assert [d["stop"] for _, _, d in events(run, "turn_end")] == ["interrupted", "end_turn"]


def test_send_validation_and_web_endpoint(tmp_path, monkeypatch):
    run, _ = setup_run(tmp_path, monkeypatch, "steer-web", [
        {"id": "alice", "command": ["neuralcode", "--acp"], "model": "m", "budget_tokens": 50000, "prompt": "hi"},
    ])
    with pytest.raises(ValueError, match="no run"):
        swarm.send("missing-run", "alice", "hi")
    with pytest.raises(ValueError, match="empty"):
        swarm.send("steer-web", "alice", "   ")
    with pytest.raises(ValueError, match="no agent"):
        swarm.send("steer-web", "bob", "hi")

    server = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/runs/steer-web/send",
            data=json.dumps({"to": "alice", "text": "hello from UI", "interrupt": True}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            body = json.loads(resp.read())
        assert body["ok"] is True and body["id"]
        queued = list((run / ".operator").glob("*.json"))
        assert len(queued) == 1
        env = json.loads(queued[0].read_text())
        assert env == {"id": body["id"], "from": "user", "to": "alice", "text": "hello from UI", "interrupt": True}

        # .operator must stay hidden from /api/runs/<id>/files
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/runs/steer-web/files", timeout=5) as resp:
            paths = [f["path"] for f in json.loads(resp.read())]
        assert not any(p.startswith(".operator") for p in paths)

        # Invalid agent -> 400
        bad_req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/runs/steer-web/send",
            data=json.dumps({"to": "ghost", "text": "hi"}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(bad_req, timeout=5)
        assert exc.value.code == 400
    finally:
        server.shutdown()
        server.server_close()

    # Finished run refuses new steers
    db = swarm.open_db("steer-web")
    swarm.log(db, None, "run_done", stopped=False, outcome="quiescent", tokens=0, cost=0.0)
    db.close()
    with pytest.raises(ValueError, match="already finished"):
        swarm.send("steer-web", "alice", "too late")
