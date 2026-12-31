"""The one tool every agent gets: send_message. A tiny MCP server over stdio.

The harness hands this to each agent when it opens a session (ACP's
session/new mcpServers), with the agent's own outbox and the team list fixed
on the command line, so a caller can't pick where a message comes from or
where it is written:

  python mailbox.py --me editor --outbox runs/<id>/agents/editor/.outbox --team editor,plot,dialogue \
                    --status runs/<id>/status.json

A call writes one JSON file into the outbox (written, then renamed, so the
harness never sees half a message) and returns. The harness picks it up,
records it, and delivers it - waking the recipient if it is idle. Nothing
here blocks: to wait for an answer, the agent ends its turn.

Standard library only: MCP over stdio is JSON-RPC, one message per line.

For the `claude` CLI it also answers permission questions: Claude Code calls `approve`
itself (--permission-prompt-tool) before an edit or a command, and the answer comes from
the agent's grants (permissions.py), given here on the command line. Each decision is
appended to .permissions.jsonl in the agent's folder, for the harness to log.
"""

import argparse
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # run as a script: find the package
from neural_swarms.permissions import decide, kind_of  # noqa: E402

MAX_BYTES = 4000  # one message; put anything longer in a file and send the path
ASKED = {}  # teammate -> when we last asked them something (until status.json catches up)

DESCRIPTION = """Send a message to a teammate (by id). It is delivered after your call returns; if they are idle it wakes them.

- To wait for an answer, END YOUR TURN. You will be woken when a message arrives. Never poll or sleep.
- expect_reply=true when you need an answer: you are then guaranteed to hear back - their reply, or a note that they ended their turn without replying, or that they failed.
- To answer a message, set in_reply_to to its number, e.g. 42 for [42].
- Say what you decided, why, and which file to read. Not just "done".
- Don't send acknowledgements, thanks or "I'm done" announcements: every message wakes someone up.
- wake=false for a note nobody has to act on now: they read it the next time they wake. (A reply to
  someone waiting on you always wakes them.)"""


def tool(team, me):
    return {
        "name": "send_message",
        "description": DESCRIPTION,
        "inputSchema": {
            "type": "object",
            "properties": {
                "to": {"type": "string", "description": "teammate id: " + ", ".join(t for t in team if t != me)
                       + " (and any agent created later)"},
                "text": {"type": "string", "description": f"the message, at most {MAX_BYTES} bytes"},
                "expect_reply": {"type": "boolean", "default": False},
                "in_reply_to": {"type": "integer", "description": "the number of the message you are answering"},
                "wake": {"type": "boolean", "default": True, "description": "false: don't wake them for this"},
            },
            "required": ["to", "text"],
        },
    }


SPAWN_DESCRIPTION = """Create a new teammate from a template, and give it a task.

- It starts right away with its template's role, and your task arrives as a request from you:
  you'll hear back (its reply, or a note that it stopped). To wait, END YOUR TURN.
- Its budget comes out of yours. Create one only when the work really splits.
- You and the agents you create can always message each other, by the name you gave."""


def spawn_tool(templates):
    return {
        "name": "spawn_agent",
        "description": SPAWN_DESCRIPTION,
        "inputSchema": {
            "type": "object",
            "properties": {
                "template": {"type": "string", "enum": templates},
                "name": {"type": "string", "description": "a new, short name: lowercase letters, digits, dashes"},
                "task": {"type": "string", "description": "what you need from it, and what to send back"},
            },
            "required": ["template", "name", "task"],
        },
    }


APPROVE_TOOL = {
    "name": "approve",
    "description": "The harness's permission check. Claude Code calls it itself; don't call it yourself.",
    "inputSchema": {"type": "object", "properties": {
        "tool_name": {"type": "string"}, "input": {"type": "object"}, "tool_use_id": {"type": "string"}},
        "required": ["tool_name", "input"]},
}

BOARD_POST_DESCRIPTION = """Post a message to a shared message-board channel (or reply inside a thread).

- Regular posts are passive: they save to the channel without waking sleeping teammates ($0 idle cost).
- To wake specific teammates, mention them with @name in the text or pass `mention: ["name"]` (use "all" sparingly).
- To reply in a thread, pass `thread_id` (the #number of the parent post). Thread replies wake thread participants unless wake=false.
- Share findings, failed attempts, bugs, and decisions here so teammates can read them without duplicate work."""


def board_post_tool(channels, team, me):
    others = [t for t in team if t != me]
    return {
        "name": "board_post",
        "description": BOARD_POST_DESCRIPTION,
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel": {"type": "string", "enum": channels, "description": "channel name: " + ", ".join(channels)},
                "text": {"type": "string", "description": f"the post, at most {MAX_BYTES} bytes"},
                "thread_id": {"type": "integer", "description": "optional post #id to reply to in a thread"},
                "mention": {
                    "type": "array", "items": {"type": "string"},
                    "description": "optional list of teammate ids to wake (" + ", ".join([*others, "all"]) + ")",
                },
                "wake": {"type": "boolean", "default": True,
                         "description": "false: don't wake thread participants on a thread reply (explicit mentions still wake)"},
            },
            "required": ["channel", "text"],
        },
    }


BOARD_READ_DESCRIPTION = """Read posts from the shared message board.

- Omit `channel` to see recent/unread posts across all your channels.
- Pass `unread_only=true` to see only posts you haven't read yet (tracks your read cursor automatically).
- Pass `thread_id` to read a specific thread (root post + all replies)."""


def board_read_tool(channels):
    return {
        "name": "board_read",
        "description": BOARD_READ_DESCRIPTION,
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel": {"type": "string", "enum": channels, "description": "channel to read (omit for all)"},
                "thread_id": {"type": "integer", "description": "read only this thread (#id and its replies)"},
                "since_id": {"type": "integer", "description": "only posts with id > since_id"},
                "unread_only": {"type": "boolean", "default": False, "description": "only posts newer than your last read"},
                "limit": {"type": "integer", "default": 25, "description": "max posts to return per channel (1..100)"},
            },
        },
    }


def approve(args, call):
    """May the agent run this tool call? -> Claude Code's answer: allow (input unchanged) or deny."""
    name, given = str(call.get("tool_name") or ""), call.get("input")
    given = given if isinstance(given, dict) else {}
    request = {"title": name, "rawInput": given}
    allow, why = decide(request, args.cwd, args.roots, args.network)
    with open(args.outbox.parent / ".permissions.jsonl", "a") as log:
        log.write(json.dumps({"title": name, "kind": kind_of(request), "decision": "allow" if allow else "deny",
                              "reason": why, "input": given}) + "\n")
    return {"behavior": "allow", "updatedInput": given} if allow else {"behavior": "deny", "message": f"Not allowed: {why}."}


SPAWNED = set()  # names we asked for that status.json may not show yet


def read_status(args):
    try:  # the harness keeps this up to date: who exists, who is busy, who may message whom
        return json.loads(args.status.read_text())
    except (OSError, ValueError):
        return {}


def spawn(args, call):
    """One spawn_agent call -> one file in the outbox. Returns (text, is_error)."""
    template, name, task = call.get("template"), str(call.get("name") or ""), str(call.get("task") or "")
    status = read_status(args)
    grant = (status.get(args.me) or {}).get("spawn") or {}
    pending = len(SPAWNED - set(status))
    if template not in (grant.get("templates") or args.templates):
        return f"No template called {template!r} you may use. Yours: {', '.join(args.templates)}.", True
    if grant and grant.get("depth", 1) < 1:
        return "You can't create agents: you were created by one, and the depth limit stops here.", True
    if grant and grant.get("left", 1) - pending < 1:
        return "You've created as many agents as you're allowed to.", True
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
        return "A name is lowercase letters, digits and dashes, e.g. writer-noir.", True
    if name in status or name in SPAWNED or name in args.team:
        return f"There is already an agent called {name}. Pick another name.", True
    if not task.strip():
        return "Give it a task.", True
    if len(task.encode()) > MAX_BYTES:
        return f"Task too long ({len(task.encode())} bytes, limit {MAX_BYTES}). Write it to a file and send the path.", True
    envelope = {"id": uuid.uuid4().hex, "spawn": template, "name": name, "task": task}
    args.outbox.mkdir(parents=True, exist_ok=True)
    temp = args.outbox / f".{envelope['id']}.tmp"
    temp.write_text(json.dumps(envelope))
    temp.rename(args.outbox / f"{envelope['id']}.json")
    SPAWNED.add(name)
    return (f"Creating `{name}` from template {template}. It starts on your task now and will answer you: "
            "end your turn to wait. (If the harness refuses - e.g. not enough budget left - you'll be told.)"), False


def send(args, call):
    """One send_message call -> one file in the outbox. Returns (text, is_error)."""
    to, text = call.get("to"), call.get("text") or ""
    status = read_status(args)
    team = set(status) | set(args.team) | SPAWNED
    if to == args.me:
        return "You can't message yourself.", True
    if to not in team:
        return f"No teammate called {to!r}. Your teammates: {', '.join(sorted(t for t in team if t != args.me))}.", True
    if not text.strip():
        return "The message is empty.", True
    mine = status.get(args.me)
    if mine and to not in mine.get("may_send", [to]) and to not in mine.get("may_reply", []):
        allowed = ", ".join(mine.get("may_send", [])) or "nobody"
        return (f"Not allowed: your policies don't let you start a conversation with {to}. You may start one with: "
                f"{allowed}. You can also reply (once) to a message you got this turn, or to a request you haven't answered yet."), True
    asking = bool(call.get("expect_reply")) and call.get("in_reply_to") is None
    try:
        seen = args.status.stat().st_mtime
    except OSError:
        seen = 0
    if asking and mine is not None and (to in mine.get("waiting_on", []) or ASKED.get(to, 0) > seen):
        return (f"You already asked {to} and are waiting for the answer. Don't ask again: END YOUR TURN now - "
                f"you'll be woken when {to} answers. (To add something, send a note: expect_reply=false.)"), True
    if len(text.encode()) > MAX_BYTES:
        return f"Too long ({len(text.encode())} bytes, limit {MAX_BYTES}). Write it to a file and send the path.", True

    envelope = {"id": uuid.uuid4().hex, "to": to, "text": text,
                "expect_reply": bool(call.get("expect_reply")), "in_reply_to": call.get("in_reply_to"),
                "wake": call.get("wake", True) is not False}
    args.outbox.mkdir(parents=True, exist_ok=True)
    temp = args.outbox / f".{envelope['id']}.tmp"
    temp.write_text(json.dumps(envelope))
    temp.rename(args.outbox / f"{envelope['id']}.json")  # atomic: the harness sees all of it or nothing
    if asking:
        ASKED[to] = time.time()
    note = ""
    them = status.get(to, {})
    if them.get("state") == "busy":
        note += f" {to} is busy right now; it will read this when its current turn ends. Don't send it again."
    elif them.get("state") == "dormant":
        note += f" {to} hasn't started yet; this message starts it." if call.get("wake", True) is not False else (
            f" {to} hasn't started yet, and a note doesn't start it.")
    elif them.get("state") in ("done", "failed"):
        note += f" {to} has {them['state']} and won't read it."
    if them.get("queued"):
        note += f" ({them['queued']} earlier message(s) are already waiting for {to}.)"
    if envelope["expect_reply"]:
        note += " You'll hear back when they answer: end your turn to wait."
    return f"Sent to {to}.{note}", False


def read_channel_posts(board_dir, channel):
    if not board_dir:
        return []
    path = board_dir / channel / "posts.json"
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def read_cursor(args):
    path = args.outbox.parent / ".board_cursor.json"
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_cursor(args, cursor):
    path = args.outbox.parent / ".board_cursor.json"
    try:
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(cursor))
        temp.replace(path)
    except OSError:
        pass


def extract_mentions(text, explicit, team, me):
    """Collect valid mentioned teammate ids (or 'all') from explicit list and @name in text."""
    found = []
    valid = set(team) | {"all"}
    for m in explicit or []:
        m = str(m or "").strip().lstrip("@")
        if m in valid and m != me and m not in found:
            found.append(m)
    for m in re.findall(r"(?<![A-Za-z0-9_-])@([a-z0-9][a-z0-9-]*)", text or ""):
        if m in valid and m != me and m not in found:
            found.append(m)
    return found


def board_post(args, call):
    """One board_post call -> one envelope in outbox. Returns (text, is_error)."""
    channel = str(call.get("channel") or "").strip().lstrip("#")
    text = str(call.get("text") or "")
    thread_id = call.get("thread_id")
    if channel not in args.channels:
        allowed = ", ".join(f"#{c}" for c in args.channels) or "none"
        return f"No channel #{channel} you may post to. Yours: {allowed}.", True
    if not text.strip():
        return "The post is empty.", True
    if len(text.encode()) > MAX_BYTES:
        return f"Too long ({len(text.encode())} bytes, limit {MAX_BYTES}). Write it to a file and post the path.", True
    if thread_id is not None:
        if not isinstance(thread_id, int) or isinstance(thread_id, bool) or thread_id < 1:
            return "thread_id must be a positive post number.", True
        existing = read_channel_posts(args.board, channel)
        if existing and not any(p.get("id") == thread_id for p in existing):
            return f"No post [#{thread_id}] in #{channel}.", True
    status = read_status(args)
    team = set(status) | set(args.team) | SPAWNED
    mentions = extract_mentions(text, call.get("mention"), team, args.me)
    client_id = uuid.uuid4().hex
    envelope = {
        "id": client_id, "board_post": True, "channel": channel, "text": text,
        "thread_id": thread_id, "mentions": mentions, "wake": call.get("wake", True) is not False,
    }
    args.outbox.mkdir(parents=True, exist_ok=True)
    temp = args.outbox / f".{client_id}.tmp"
    temp.write_text(json.dumps(envelope))
    temp.rename(args.outbox / f"{client_id}.json")
    # Wait briefly so the harness assigns the real post #id if it's ticking fast
    post_id = None
    deadline = time.time() + 0.45
    while time.time() < deadline:
        for p in reversed(read_channel_posts(args.board, channel)):
            if p.get("client_id") == client_id:
                post_id = p.get("id")
                break
        if post_id is not None:
            break
        time.sleep(0.025)
    if post_id is not None:
        cur = read_cursor(args)
        if post_id > int(cur.get(channel) or 0):
            cur[channel] = post_id
            save_cursor(args, cur)
    tag = f"[#{post_id}] " if post_id is not None else ""
    extra = []
    if thread_id is not None:
        extra.append(f"in thread [#{thread_id}]")
    if mentions:
        extra.append("waking " + ", ".join(f"@{m}" for m in mentions))
    elif thread_id is None:
        extra.append("passive post, no teammates woken")
    return f"Posted {tag}to #{channel} ({'; '.join(extra)}).", False


def format_post(p):
    head = f"[#{p['id']}] {p['author']}"
    if p.get("thread_id"):
        head += f" (re [#{p['thread_id']}])"
    if p.get("mentions"):
        head += " " + " ".join(f"@{m}" for m in p["mentions"])
    lines = str(p.get("text") or "").splitlines()
    if len(lines) <= 1:
        return f"{head}: {lines[0] if lines else ''}"
    return head + ":\n" + "\n".join(f"  │ {ln}" for ln in lines)


def board_read(args, call):
    """Read posts from one or all allowed channels. Updates per-channel read cursor."""
    channel = call.get("channel")
    if channel is not None:
        channel = str(channel).strip().lstrip("#")
        if channel not in args.channels:
            allowed = ", ".join(f"#{c}" for c in args.channels) or "none"
            return f"No channel #{channel} you may read. Yours: {allowed}.", True
        channels = [channel]
    else:
        channels = list(args.channels)
    thread_id = call.get("thread_id")
    since_id = call.get("since_id")
    unread_only = bool(call.get("unread_only"))
    try:
        limit = max(1, min(100, int(call.get("limit") or 25)))
    except (TypeError, ValueError):
        limit = 25

    cursor = read_cursor(args)
    cursor_changed = False
    sections = []
    for ch in channels:
        posts = read_channel_posts(args.board, ch)
        total = len(posts)
        if thread_id is not None:
            posts = [p for p in posts if p.get("id") == thread_id or p.get("thread_id") == thread_id]
        else:
            floor = int(since_id) if isinstance(since_id, int) else 0
            if unread_only:
                floor = max(floor, int(cursor.get(ch) or 0))
            if floor:
                posts = [p for p in posts if int(p.get("id") or 0) > floor]
        shown = posts[-limit:]
        if shown:
            top = max(int(p.get("id") or 0) for p in shown)
            if top > int(cursor.get(ch) or 0):
                cursor[ch] = top
                cursor_changed = True
            header = f"#{ch} ({len(shown)} of {total} posts" + (f", thread [#{thread_id}]" if thread_id else "") + "):"
            sections.append(header + "\n" + "\n".join(format_post(p) for p in shown))
        elif channel is not None or thread_id is None:
            sections.append(f"#{ch}: no {'unread ' if unread_only else ''}posts ({total} total).")
    if cursor_changed:
        save_cursor(args, cursor)
    return "\n\n".join(sections) if sections else "No posts found.", False


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--me", required=True)
    parser.add_argument("--outbox", required=True, type=Path)
    parser.add_argument("--team", required=True, type=lambda s: s.split(","))
    parser.add_argument("--status", required=True, type=Path)
    parser.add_argument("--templates", default="", type=lambda s: [t for t in s.split(",") if t])  # may spawn from
    parser.add_argument("--board", type=Path)  # runs/<id>/board (read-only channel snapshots)
    parser.add_argument("--channels", default="", type=lambda s: [c for c in s.split(",") if c])  # allowed channels
    # Only for the `claude` CLI: answer its permission questions from these grants.
    parser.add_argument("--roots", type=lambda s: [r for r in s.split(os.pathsep) if r])  # folders it may write
    parser.add_argument("--cwd", default=".")
    parser.add_argument("--network", action="store_true")
    args = parser.parse_args()

    for line in sys.stdin:
        if not line.strip():
            continue
        message = json.loads(line)
        if "id" not in message:
            continue  # a notification (e.g. notifications/initialized): nothing to answer
        method, params = message.get("method"), message.get("params") or {}
        if method == "initialize":
            result = {"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                      "capabilities": {"tools": {}}, "serverInfo": {"name": "swarm", "version": "0.1"}}
        elif method == "tools/list":
            tools = [tool(args.team, args.me)]
            if args.channels:
                tools += [board_post_tool(args.channels, args.team, args.me), board_read_tool(args.channels)]
            if args.templates:
                tools.append(spawn_tool(args.templates))
            if args.roots is not None:
                tools.append(APPROVE_TOOL)
            result = {"tools": tools}
        elif method == "tools/call" and params.get("name") == "send_message":
            text, failed = send(args, params.get("arguments") or {})
            result = {"content": [{"type": "text", "text": text}], "isError": failed}
        elif method == "tools/call" and params.get("name") == "board_post" and args.channels:
            text, failed = board_post(args, params.get("arguments") or {})
            result = {"content": [{"type": "text", "text": text}], "isError": failed}
        elif method == "tools/call" and params.get("name") == "board_read" and args.channels:
            text, failed = board_read(args, params.get("arguments") or {})
            result = {"content": [{"type": "text", "text": text}], "isError": failed}
        elif method == "tools/call" and params.get("name") == "spawn_agent" and args.templates:
            text, failed = spawn(args, params.get("arguments") or {})
            result = {"content": [{"type": "text", "text": text}], "isError": failed}
        elif method == "tools/call" and params.get("name") == "approve" and args.roots is not None:
            answer = approve(args, params.get("arguments") or {})
            result = {"content": [{"type": "text", "text": json.dumps(answer)}]}
        elif method == "ping":
            result = {}
        else:
            reply = {"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": f"unknown method {method}"}}
            print(json.dumps(reply), flush=True)
            continue
        print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)


if __name__ == "__main__":
    main()
