"""Resuming a finished swarm: persistent sessions across ACP, Claude CLI, Codex CLI, multi-agent, and web API."""

import asyncio
import json
import sqlite3
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from neural_swarms import swarm, web

# Fake ACP agent supporting session/load with replay history, persisted in a JSON file per agent.
FAKE_ACP_PERSIST = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

store = Path(os.environ["ACP_STORE"])
can_load = os.environ.get("ACP_LOAD", "1") == "1"
sessions = json.loads(store.read_text()) if store.exists() else {}

def save():
    store.write_text(json.dumps(sessions))

def send(msg):
    print(json.dumps({"jsonrpc": "2.0", **msg}), flush=True)

def say(sid, text):
    send({"method": "session/update", "params": {"sessionId": sid, "update": {
        "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text + "\n"}}}})

def report_usage(sid, tokens):
    send({"method": "session/update", "params": {"sessionId": sid, "update": {
        "sessionUpdate": "usage_update", "used": tokens,
        "_meta": {"neuralcode": {"session_usage": {"prompt_tokens": tokens, "completion_tokens": 0, "cached_tokens": 0}}}}}})

cur_sid = None
for raw in sys.stdin:
    msg = json.loads(raw)
    method, rid = msg.get("method"), msg.get("id")
    if method == "initialize":
        caps = {"loadSession": True} if can_load else {}
        send({"id": rid, "result": {"protocolVersion": 1, "agentCapabilities": caps}})
    elif method == "session/new":
        cur_sid = f"acp-{Path.cwd().name}-{len(sessions) + 1}"
        sessions[cur_sid] = {"history": [], "loaded": False}
        save()
        send({"id": rid, "result": {"sessionId": cur_sid}})
    elif method == "session/load":
        sid = msg["params"]["sessionId"]
        if sid not in sessions:
            send({"id": rid, "error": {"code": -32000, "message": "unknown session"}})
            continue
        cur_sid = sid
        sessions[sid]["loaded"] = True
        save()
        # Replay prior text during session/load (must NOT be duplicated into events.db!)
        for old in sessions[sid]["history"]:
            say(sid, f"REPLAYED: {old}")
        send({"id": rid, "result": {"sessionId": sid}})
    elif method == "session/prompt":
        sid = msg["params"]["sessionId"]
        text = msg["params"]["prompt"][0]["text"]
        sessions[sid]["history"].append(text)
        save()
        if "BURN_BUDGET" in text and "operator steering message" not in text:
            report_usage(sid, 1000)
            say(sid, "burned budget")
        elif "SEND_TO_BOB" in text:
            # Drop a real message in our outbox (as mailbox.py does) to wake bob!
            outbox = Path.cwd() / ".outbox"
            outbox.mkdir(exist_ok=True)
            env = {"id": f"m-{len(sessions[sid]['history'])}", "to": "bob",
                   "text": "hey bob confirm status", "expect_reply": True, "in_reply_to": None, "wake": True}
            (outbox / f"{env['id']}.json").write_text(json.dumps(env))
            say(sid, "asked bob")
        elif "hey bob confirm status" in text:
            outbox = Path.cwd() / ".outbox"
            outbox.mkdir(exist_ok=True)
            env = {"id": f"r-{len(sessions[sid]['history'])}", "to": "alice",
                   "text": "bob confirmed with memory=" + ("yes" if sessions[sid]["loaded"] else "no"),
                   "expect_reply": False, "in_reply_to": None, "wake": True}
            (outbox / f"{env['id']}.json").write_text(json.dumps(env))
            say(sid, "replied to alice")
        elif "bob confirmed" in text:
            say(sid, "FINAL: " + [l[2:] for l in text.splitlines() if l.startswith("│ ")][0])
        elif "operator steering message" in text:
            has_role = "ROLE_SECRET_ALPHA7" in text
            remembered = any("ROLE_SECRET_ALPHA7" in h for h in sessions[sid]["history"])
            has_recap = "Prior run recap" in text
            q = [l[2:] for l in text.splitlines() if l.startswith("│ ")]
            say(sid, f"ANSWER loaded={sessions[sid]['loaded']} remembered={remembered} has_role={has_role} recap={has_recap} q={'|'.join(q)}")
        else:
            say(sid, f"INITIAL_OK ({Path.cwd().name})")
        send({"id": rid, "result": {"stopReason": "end_turn"}})
'''

FAKE_CLAUDE_RESUME = r'''#!/usr/bin/env python3
import json, os, sys

calls = os.environ["FAKE_CLAUDE_CALLS"]
msg = json.loads(sys.stdin.readline())
with open(calls, "a") as f:
    f.write(json.dumps({"args": sys.argv[1:], "prompt": msg["message"]["content"]}) + "\n")
def out(e): print(json.dumps(e), flush=True)
usage = {"input_tokens": 100, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 25}
resumed = "--resume" in sys.argv
out({"type": "system", "subtype": "init"})
reply = f"CLAUDE_RESUMED={resumed}"
out({"type": "assistant", "message": {"id": f"m-{resumed}", "usage": usage, "content": [{"type": "text", "text": reply}]}})
out({"type": "result", "subtype": "success", "is_error": False, "result": reply, "total_cost_usd": 0.10})
sys.stdin.read()
'''

FAKE_CODEX_RESUME = r'''#!/usr/bin/env python3
import json, os, sys

calls = os.environ["FAKE_CODEX_CALLS"]
with open(calls, "a") as f:
    f.write(json.dumps({"args": sys.argv[1:]}) + "\n")
def out(e): print(json.dumps(e), flush=True)
resumed = "resume" in sys.argv
if not resumed:
    out({"type": "thread.started", "thread_id": "thread-codex-99"})
out({"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": f"CODEX_RESUMED={resumed}"}})
out({"type": "turn.completed", "usage": {"input_tokens": 80, "cached_input_tokens": 0, "output_tokens": 20}})
'''


def make_script(tmp_path, name, source):
    p = tmp_path / "bin" / name
    p.parent.mkdir(exist_ok=True)
    p.write_text(source)
    p.chmod(0o755)
    return str(p)


def setup_env(tmp_path, monkeypatch, run_id, agents, start=None, budget=100000):
    runs = tmp_path / "runs"
    reqs = tmp_path / "requests"
    run = runs / run_id
    (run / "agents").mkdir(parents=True)
    monkeypatch.setattr(swarm, "RUNS", runs)
    monkeypatch.setattr(swarm, "REQUESTS", reqs)
    monkeypatch.setattr(swarm, "ensure_supervisor", lambda *a, **k: True)
    monkeypatch.setattr(swarm, "prices", lambda models: {})
    monkeypatch.setattr(web, "RUNS", runs)
    spec = {
        "name": run_id, "goal": "test resume", "agents": agents,
        "start": start if start is not None else [a["id"] for a in agents],
        "budget_tokens": budget,
    }
    (run / "swarm.json").write_text(json.dumps(spec))
    return run, reqs


def events(run, kind=None):
    db = sqlite3.connect(run / "events.db")
    try:
        q = "select agent, type, data from events" + (" where type = ?" if kind else "") + " order by id"
        return [(a, t, json.loads(d)) for a, t, d in db.execute(q, (kind,) if kind else ()).fetchall()]
    finally:
        db.close()


def test_acp_session_load_resume_and_replay_suppression(tmp_path, monkeypatch):
    acp = make_script(tmp_path, "acp", FAKE_ACP_PERSIST)
    monkeypatch.setenv("ACP_STORE", str(tmp_path / "acp-store.json"))
    monkeypatch.setenv("ACP_LOAD", "1")
    run, reqs = setup_env(tmp_path, monkeypatch, "res-acp", [
        {"id": "alice", "command": [sys.executable, acp], "model": "m", "budget_tokens": 50000,
         "prompt": "You know ROLE_SECRET_ALPHA7."},
        {"id": "bob", "command": [sys.executable, acp], "model": "m", "budget_tokens": 50000,
         "prompt": "You are bob."},
    ])
    # Run 1
    asyncio.run(swarm.run_swarm("res-acp"))
    assert swarm.status("res-acp") == "finished"
    state = json.loads((run / "state.json").read_text())
    alice_sid = state["agents"]["alice"]["session"]
    bob_sid = state["agents"]["bob"]["session"]
    assert alice_sid and bob_sid

    # Resume messaging ONLY alice
    cids, after_id = swarm.resume("res-acp", [("alice", "recall the secret")], sender="god", start_supervisor=False)
    assert len(cids) == 1
    assert (run / ".resuming").exists()
    assert (reqs / "res-acp.json").exists()
    assert swarm.status("res-acp") == "resuming"

    # Run 2 (the resumed harness)
    asyncio.run(swarm.run_swarm("res-acp"))
    assert not (run / ".resuming").exists()
    assert swarm.status("res-acp") == "finished"

    code, info = swarm.wait_steer("res-acp", cids[0], wait_reply=True, timeout=5, after_id=after_id)
    assert code == 0 and info["state"] == "replied"
    # Native session/load succeeded: remembered prior turn, did NOT re-send role prompt, no recap needed
    assert "loaded=True remembered=True has_role=False recap=False q=recall the secret" in info["reply"]
    # Replayed chunks from session/load must NOT be logged into events.db!
    all_texts = [d["text"] for _, _, d in events(run, "text")]
    assert not any("REPLAYED:" in t for t in all_texts)
    # Bob stayed dormant during resume #1, yet his saved session ID is preserved for resume #2!
    state2 = json.loads((run / "state.json").read_text())
    assert state2["agents"]["bob"]["session"] == bob_sid
    # Resumed event logged, and bob wasn't marked "never started"
    assert len(events(run, "run_resumed")) == 1
    bob_dones = [d for a, _, d in events(run, "agent_done") if a == "bob"]
    assert bob_dones[-1]["stop"] == "quiescent" and bob_dones[-1]["turns"] == 1


def test_acp_resume_fallback_recap_when_load_unsupported_or_no_state(tmp_path, monkeypatch):
    acp = make_script(tmp_path, "acp", FAKE_ACP_PERSIST)
    monkeypatch.setenv("ACP_STORE", str(tmp_path / "acp-store.json"))
    monkeypatch.setenv("ACP_LOAD", "0")
    run, _ = setup_env(tmp_path, monkeypatch, "res-fallback", [
        {"id": "alice", "command": [sys.executable, acp], "model": "m", "budget_tokens": 50000,
         "prompt": "You know ROLE_SECRET_ALPHA7."},
    ])
    asyncio.run(swarm.run_swarm("res-fallback"))
    # Simulate an older run without state.json
    (run / "state.json").unlink()
    cids, after_id = swarm.resume("res-fallback", [("alice", "follow up")], start_supervisor=False)
    asyncio.run(swarm.run_swarm("res-fallback"))
    code, info = swarm.wait_steer("res-fallback", cids[0], wait_reply=True, timeout=5, after_id=after_id)
    assert code == 0
    # Fell back cleanly to a new session with role prompt (and recap when turns > 0)
    assert "loaded=False" in info["reply"] and "has_role=True" in info["reply"]


def test_claude_cli_resume_uses_same_session_id_and_accumulates_usage(tmp_path, monkeypatch):
    claude_bin = make_script(tmp_path, "claude", FAKE_CLAUDE_RESUME)
    calls = tmp_path / "claude-calls.jsonl"
    monkeypatch.setenv("FAKE_CLAUDE_CALLS", str(calls))
    run, _ = setup_env(tmp_path, monkeypatch, "res-claude", [
        {"id": "coder", "command": [claude_bin], "adapter": "claude", "model": "sonnet",
         "budget_tokens": 50000, "prompt": "initial task"},
    ])
    asyncio.run(swarm.run_swarm("res-claude"))
    cids, after_id = swarm.resume("res-claude", [("coder", "quick question")], start_supervisor=False)
    asyncio.run(swarm.run_swarm("res-claude"))

    code, info = swarm.wait_steer("res-claude", cids[0], wait_reply=True, timeout=5, after_id=after_id)
    assert code == 0 and info["reply"] == "CLAUDE_RESUMED=True"
    seen = [json.loads(line) for line in calls.read_text().splitlines()]
    assert len(seen) == 2
    sid_1 = seen[0]["args"][seen[0]["args"].index("--session-id") + 1]
    sid_2 = seen[1]["args"][seen[1]["args"].index("--resume") + 1]
    assert sid_1 == sid_2
    assert "initial task" not in seen[1]["prompt"] and "quick question" in seen[1]["prompt"]
    state = json.loads((run / "state.json").read_text())
    assert state["agents"]["coder"]["tokens"] == 250  # 125 + 125
    assert state["agents"]["coder"]["cost"] == pytest.approx(0.20)


def test_codex_cli_resume_uses_saved_thread_id(tmp_path, monkeypatch):
    codex_bin = make_script(tmp_path, "codex", FAKE_CODEX_RESUME)
    calls = tmp_path / "codex-calls.jsonl"
    monkeypatch.setenv("FAKE_CODEX_CALLS", str(calls))
    run, _ = setup_env(tmp_path, monkeypatch, "res-codex", [
        {"id": "coder", "command": [codex_bin], "adapter": "codex", "model": "o3",
         "budget_tokens": 50000, "prompt": "initial task"},
    ])
    asyncio.run(swarm.run_swarm("res-codex"))
    cids, after_id = swarm.resume("res-codex", [("coder", "check tests")], start_supervisor=False)
    asyncio.run(swarm.run_swarm("res-codex"))

    code, info = swarm.wait_steer("res-codex", cids[0], wait_reply=True, timeout=5, after_id=after_id)
    assert code == 0 and info["reply"] == "CODEX_RESUMED=True"
    seen = [json.loads(line) for line in calls.read_text().splitlines()]
    assert "resume" in seen[1]["args"]
    idx = seen[1]["args"].index("resume")
    assert seen[1]["args"][idx + 1] == "thread-codex-99"
    state = json.loads((run / "state.json").read_text())
    assert state["agents"]["coder"]["tokens"] == 200  # 100 + 100


def test_resumed_agent_can_wake_teammate_with_its_saved_session(tmp_path, monkeypatch):
    acp = make_script(tmp_path, "acp", FAKE_ACP_PERSIST)
    monkeypatch.setenv("ACP_STORE", str(tmp_path / "acp-store.json"))
    monkeypatch.setenv("ACP_LOAD", "1")
    run, _ = setup_env(tmp_path, monkeypatch, "res-team", [
        {"id": "alice", "command": [sys.executable, acp], "model": "m", "budget_tokens": 50000, "prompt": "alice"},
        {"id": "bob", "command": [sys.executable, acp], "model": "m", "budget_tokens": 50000, "prompt": "bob"},
    ])
    asyncio.run(swarm.run_swarm("res-team"))

    # Wake ONLY alice; alice messages bob -> bob wakes with HIS saved session and answers alice!
    swarm.resume("res-team", [("alice", "SEND_TO_BOB")], start_supervisor=False)
    asyncio.run(swarm.run_swarm("res-team"))

    alice_texts = [d["text"] for a, _, d in events(run, "text") if a == "alice"]
    assert any("FINAL: bob confirmed with memory=yes" in t for t in alice_texts)


def test_multi_agent_resume_and_add_budget(tmp_path, monkeypatch):
    acp = make_script(tmp_path, "acp", FAKE_ACP_PERSIST)
    monkeypatch.setenv("ACP_STORE", str(tmp_path / "acp-store.json"))
    monkeypatch.setenv("ACP_LOAD", "1")
    run, _ = setup_env(tmp_path, monkeypatch, "res-budget", [
        {"id": "alice", "command": [sys.executable, acp], "model": "m", "budget_tokens": 500, "prompt": "BURN_BUDGET"},
        {"id": "bob", "command": [sys.executable, acp], "model": "m", "budget_tokens": 500, "prompt": "bob"},
    ], budget=1000)
    asyncio.run(swarm.run_swarm("res-budget"))
    assert swarm.summary("res-budget")["outcome"] == "out of budget"

    # Resume both agents with extra budget!
    swarm.resume("res-budget", [("alice", "keep going"), ("bob", "you too")], add_budget=5000, start_supervisor=False)
    asyncio.run(swarm.run_swarm("res-budget"))
    info = swarm.summary("res-budget")
    assert info["state"] == "finished" and info["outcome"] == "quiescent"
    texts = {a: [d["text"] for who, _, d in events(run, "text") if who == a] for a in ("alice", "bob")}
    assert any("keep going" in t for t in texts["alice"])
    assert any("you too" in t for t in texts["bob"])


def test_resume_validation_and_web_endpoint(tmp_path, monkeypatch):
    run, reqs = setup_env(tmp_path, monkeypatch, "res-web", [
        {"id": "alice", "command": ["neuralcode", "--acp"], "model": "m", "budget_tokens": 50000, "prompt": "hi"},
        {"id": "bob", "command": ["neuralcode", "--acp"], "model": "m", "budget_tokens": 50000, "prompt": "hi"},
    ])
    db = swarm.open_db("res-web")
    swarm.log(db, None, "run_start", name="res-web", goal="g", agents=["alice", "bob"])

    # Still running -> resume refused
    with pytest.raises(ValueError, match="still running"):
        swarm.resume("res-web", [("alice", "hi")], start_supervisor=False)

    # Mark finished -> send refused, resume allowed!
    swarm.log(db, None, "run_done", stopped=False, outcome="quiescent", tokens=0, cost=0.0)
    db.close()
    with pytest.raises(ValueError, match="already finished"):
        swarm.send("res-web", "alice", "hi")

    server = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/runs/res-web/resume",
            data=json.dumps({"messages": [{"to": "alice", "text": "part 1"}, {"to": "bob", "text": "part 2"}],
                             "add_budget": 10000}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            body = json.loads(resp.read())
        assert body["ok"] is True and len(body["ids"]) == 2
        assert (run / ".resuming").exists() and (reqs / "res-web.json").exists()
        assert len(list((run / ".operator").glob("*.json"))) == 2

        # .resuming and .operator must stay hidden from /api/runs/<id>/files
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/runs/res-web/files", timeout=5) as resp:
            paths = [f["path"] for f in json.loads(resp.read())]
        assert not any(p.startswith((".operator", ".resuming")) for p in paths)

        # /api/runs reports state == "resuming"
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/runs", timeout=5) as resp:
            runs_list = json.loads(resp.read())
        assert runs_list[0]["state"] == "resuming"

        # Second resume while already resuming -> 400
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req, timeout=5)
        assert exc.value.code == 400
    finally:
        server.shutdown()
        server.server_close()
