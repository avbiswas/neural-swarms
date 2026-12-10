"""The swarm harness: launch a swarm, get an ID, follow it.

  uv run swarm.py up                       the supervisor + web view at http://localhost:8642 (run it once, in a terminal)
  uv run swarm.py launch control/swarm.yaml   validate, ask the supervisor to start it, print its ID
  uv run swarm.py watch <id>               stream what every agent is doing
  uv run swarm.py ls                       every run and how it's doing
  uv run swarm.py stop <id>                stop a run

If you are an agent: run `launch` and hand the user the ID. Never start the
supervisor (`up`) yourself; the user runs it in their own terminal. `launch`
starts no processes - it only writes a request file and returns.

Why a supervisor? The neural-swarm-god agent runs `launch` from inside its own sandbox (no
network, writes only in the repo), and child processes inherit a sandbox. So
`launch` only drops a request in control/requests/, and the supervisor - which
you started, outside any sandbox - starts the harness for it.

Agents talk with one tool, send_message (mailbox.py). To wait, an agent ends
its turn; the PostOffice below wakes it with a new prompt when mail arrives.
The run ends when nobody is working and no mail is left.

Everything a run does lands in runs/<id>/events.db. The harness is the only
writer; every view (watch now, tmux and the web later) just reads it.

Also usable from Python:  from swarm import launch;  run_id = launch("control/swarm.yaml")
"""

import argparse
import asyncio
import json
import os
import secrets
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from pydantic import ValidationError

from config import Caps, load
from validate import validate

ROOT = Path(__file__).resolve().parent
RUNS = ROOT / "runs"
REQUESTS = ROOT / "control" / "requests"
HEARTBEAT = ROOT / "control" / "supervisor.alive"


# ---------------------------------------------------------------- the log

def open_db(run_id):
    db = sqlite3.connect(RUNS / run_id / "events.db", isolation_level=None)  # autocommit
    db.execute("pragma journal_mode=wal")  # readers never block the writer
    db.execute("""create table if not exists events (
        id integer primary key, ts real, agent text, type text, data text)""")
    # Every message, once: (sender, client_id) is unique, so a file read twice isn't sent twice.
    db.execute("""create table if not exists messages (
        id integer primary key, ts real, sender text, recipient text, client_id text,
        text text, expect_reply integer, in_reply_to integer, unique (sender, client_id))""")
    return db


def log(db, agent, type_, **data):
    db.execute("insert into events (ts, agent, type, data) values (?, ?, ?, ?)",
               (time.time(), agent, type_, json.dumps(data)))


# ---------------------------------------------------------------- launch

def launch(path, caps=None):
    """Validate a swarm file, ask the supervisor to start it, return its ID."""
    path = Path(path)
    caps = caps or Caps()
    config = load(path)
    problems = validate(config, caps, base=path.parent)
    if problems:
        raise ValueError("\n".join(problems))

    run_id = f"{config.name}-{secrets.token_hex(2)}"
    run = RUNS / run_id
    run.mkdir(parents=True)

    shared = [run / "shared" / name for name in config.swarm.shared]
    for folder in shared:
        folder.mkdir(parents=True)

    # Freeze what was launched: prompt files are read now, so later edits to
    # control/ can't change a run that already started. Every prompt also gets
    # told where things are - paths only exist once the run does.
    frozen = config.model_dump()
    for agent, spec in zip(config.agents, frozen["agents"]):
        if agent.prompt_file:
            spec["prompt"] = (path.parent / agent.prompt_file).read_text()
            spec["prompt_file"] = None
        spec["prompt"] = spec["prompt"].rstrip() + "\n\n" + where_things_are(config, run, agent.id)
        (run / "agents" / agent.id).mkdir(parents=True)
        if Path(agent.command[0]).name == "neuralcode":
            # neural-code may write only inside its own folder; this lets it write the
            # shared ones too (its permission check and its OS sandbox both read it).
            # The file lives outside the agent's folder, so the agent can't edit it.
            folders = [str(f) for f in shared]
            settings = run / "settings" / f"{agent.id}.json"
            settings.parent.mkdir(exist_ok=True)
            settings.write_text(json.dumps(
                {"permissions": {"write_paths": folders}, "sandbox": {"write_paths": folders}}, indent=2))
            spec["command"] = [*agent.command, "--settings", str(settings)]
    (run / "swarm.json").write_text(json.dumps(frozen, indent=2))

    REQUESTS.mkdir(parents=True, exist_ok=True)
    (REQUESTS / f"{run_id}.json").write_text(json.dumps({"id": run_id}))
    return run_id


def where_things_are(config, run, me):
    """The part of every prompt the harness writes: whose folder is where."""
    lines = ["## Where things are (added by the harness)", "",
             f"You are `{me}`. Your folder is {run / 'agents' / me}/ - your working directory. Keep your own work there.",
             "", "Your teammates, all working at the same time as you. You can read their folders, not write in them:"]
    lines += [f"- `{a.id}`: {run / 'agents' / a.id}/" for a in config.agents if a.id != me]
    if config.swarm.shared:
        lines += ["", "Shared folders - every agent can read and write them:"]
        lines += [f"- {run / 'shared' / name}/" for name in config.swarm.shared]
    lines += ["", "Everyone started when you did, so a teammate's file may not exist yet.",
              "", "## Talking to teammates", "",
              "Use the send_message tool. To wait for a teammate, END YOUR TURN: you'll be woken when a",
              "message arrives, in this same conversation. Don't poll, sleep or keep checking folders.",
              "When you need an answer, send with expect_reply=true. When you answer a message, set",
              "in_reply_to to its number. Say what you decided, why, and which file to read."]
    return "\n".join(lines)


def supervisor_url():
    """The web view's address if a supervisor is up, else None."""
    if HEARTBEAT.exists() and time.time() - HEARTBEAT.stat().st_mtime < 5:
        return HEARTBEAT.read_text().strip() or None
    return None


# ---------------------------------------------------------------- the supervisor

def up(port=8642):
    """Start the web view, then a harness for every launch request. Ctrl-C to quit (runs keep going)."""
    import web

    REQUESTS.mkdir(parents=True, exist_ok=True)
    url = web.serve(port)
    print(f"supervisor up · {url} · watching {REQUESTS.relative_to(ROOT)}/ · ctrl-c to quit", flush=True)
    running = {}
    while True:
        HEARTBEAT.write_text(url)  # "I'm alive", and where to look
        for request in sorted(REQUESTS.glob("*.json")):
            try:
                run_id = json.loads(request.read_text())["id"]
                request.unlink()
            except FileNotFoundError:
                continue  # another supervisor took it
            out = open(RUNS / run_id / "harness.log", "w")  # noqa: SIM115 - the harness keeps it
            running[run_id] = subprocess.Popen(
                [sys.executable, __file__, "run", run_id],
                stdout=out, stderr=out, stdin=subprocess.DEVNULL,
                start_new_session=True,  # its own process group: ctrl-c here doesn't kill it
            )
            print(f"▶ started {run_id}    {url}/#/run/{run_id}", flush=True)
        for run_id, process in list(running.items()):
            if process.poll() is not None:
                print(f"■ finished {run_id}", flush=True)
                del running[run_id]
        time.sleep(0.5)


# ---------------------------------------------------------------- the harness

MAX_TURNS = 20  # turns per agent: the first one, then every wake-up
TURN_TIMEOUT = 15 * 60  # seconds
MAX_SENDS = 10  # messages per turn


def agent_env():
    """Our environment minus our own virtualenv: an agent's `python` is the user's, not the harness's."""
    env = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "VIRTUAL_ENV_PROMPT")}
    ours = str(ROOT / ".venv")
    env["PATH"] = os.pathsep.join(p for p in env.get("PATH", "").split(os.pathsep) if not p.startswith(ours))
    return env


class Agent:
    """One ACP agent over stdio: JSON-RPC, one message per line, both directions.

    A session stays open for the whole run. Each prompt is one turn; between
    turns the agent is idle, and a message wakes it with a new prompt in the
    same session, so it remembers everything.
    """

    def __init__(self, spec, run, db, team):
        self.spec, self.id, self.db, self.team = spec, spec["id"], db, team
        self.status = run / "status.json"  # who is busy: the PostOffice writes it, mailbox.py reads it
        self.cwd = run / "agents" / self.id
        self.cwd.mkdir(parents=True, exist_ok=True)
        self.outbox = self.cwd / ".outbox"  # send_message writes here; only the harness reads it
        (run / "logs").mkdir(exist_ok=True)
        self.stderr = open(run / "logs" / f"{self.id}.stderr", "w")  # noqa: SIM115 - the agent's own complaints
        self.pending = {}  # request id -> future
        self.next_id = 0
        self.line = ""  # text that hasn't reached a newline yet
        self.tokens = 0
        # the post office's view of it
        self.state = "starting"  # -> idle <-> busy, and finally done or failed
        self.inbox = []  # delivered, not yet shown to the agent
        self.turns = 0
        self.handling = []  # requests (expect_reply) shown to it in this turn
        self.sends = 0  # messages sent in this turn

    async def open(self):
        command = [arg.replace("{model}", self.spec["model"]) for arg in self.spec["command"]]
        self.proc = await asyncio.create_subprocess_exec(
            *command, cwd=self.cwd,
            env={**agent_env(), "MODEL": self.spec["model"]},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.stderr,
            limit=16 * 1024 * 1024,  # one JSON message per line, and tool output can be big
        )
        self.reader = asyncio.create_task(self.read())
        await self.request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        mailbox = {"name": "swarm", "command": sys.executable, "env": [], "args": [
            str(ROOT / "mailbox.py"), "--me", self.id, "--outbox", str(self.outbox), "--team", ",".join(self.team),
            "--status", str(self.status)]}
        session = await self.request("session/new", {"cwd": str(self.cwd), "mcpServers": [mailbox]})
        self.session = session["sessionId"]

    async def prompt(self, text):
        result = await self.request("session/prompt", {
            "sessionId": self.session, "prompt": [{"type": "text", "text": text}]})
        self.flush()
        return result

    async def close(self):
        if getattr(self, "proc", None) and self.proc.returncode is None:
            self.proc.stdin.close()
            try:
                await asyncio.wait_for(self.proc.wait(), 5)
            except TimeoutError:
                self.proc.kill()

    def send(self, message):
        self.proc.stdin.write((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode())

    async def request(self, method, params):
        self.next_id += 1
        future = asyncio.get_running_loop().create_future()
        self.pending[self.next_id] = future
        self.send({"id": self.next_id, "method": method, "params": params})
        return await future

    async def read(self):
        async for raw in self.proc.stdout:
            message = json.loads(raw)
            if "method" not in message:  # an answer to one of our requests
                future = self.pending.pop(message["id"])
                if "error" in message:
                    future.set_exception(RuntimeError(message["error"].get("message")))
                else:
                    future.set_result(message["result"])
            elif message["method"] == "session/update":
                self.on_update(message["params"]["update"])
            elif message["method"] == "session/request_permission":
                # Permissions get their own stage. Until then: no, and write it down.
                self.flush()
                log(self.db, self.id, "permission", title=message["params"]["toolCall"].get("title"),
                    decision="deny")
                self.send({"id": message["id"], "result": {
                    "outcome": {"outcome": "selected", "optionId": "reject_once"}}})
        for future in self.pending.values():  # the agent died mid-request
            future.set_exception(RuntimeError("agent exited"))

    def on_update(self, update):
        kind = update["sessionUpdate"]
        if kind == "agent_message_chunk":
            # Agents may send a word at a time. Log whole lines, so agents
            # writing at the same time don't get mixed up mid-line.
            self.line += update["content"].get("text", "")
            *done, self.line = self.line.split("\n")
            for text in done:
                log(self.db, self.id, "text", text=text)
            return
        self.flush()
        if kind == "tool_call":
            log(self.db, self.id, "tool_call", call=update.get("toolCallId"), title=update.get("title"),
                kind=update.get("kind"), input=update.get("rawInput"))
        elif kind == "tool_call_update" and update.get("status") in ("completed", "failed"):
            log(self.db, self.id, "tool_result", call=update.get("toolCallId"), status=update["status"],
                output=str(update.get("rawOutput") or "")[:2000])
        elif kind == "usage_update":
            meta = update.get("_meta", {}).get("neuralcode", {})
            session = meta.get("session_usage") or {}
            self.tokens = (session.get("prompt_tokens") or 0) + (session.get("completion_tokens") or 0) or self.tokens
            log(self.db, self.id, "usage", used=update.get("used"), session=meta.get("session_usage"))

    def flush(self):
        if self.line.strip():
            log(self.db, self.id, "text", text=self.line)
        self.line = ""


class PostOffice:
    """Delivers messages and wakes agents. The only thing that decides who runs next.

    An agent sends by writing a file into its own outbox (mailbox.py). We pick
    it up, record it, and put it in the recipient's inbox. An idle agent with
    mail gets one prompt holding all of it. A busy one gets it when its turn
    ends. When nobody is busy and no mail is left, the swarm is done.

    A message sent with expect_reply is a request: the sender is owed exactly
    one answer - the reply, a receipt ("ended its turn without replying"),
    or a failure. Those answers never ask for anything back, so they can't loop.
    """

    def __init__(self, run, swarm, db):
        self.db = db
        team = [spec["id"] for spec in swarm["agents"]]
        self.agents = {spec["id"]: Agent(spec, run, db, team) for spec in swarm["agents"]}
        self.requests = {}  # message id -> (from, to): answers still owed
        self.changed = asyncio.Event()
        self.turns = set()  # running turn tasks

    # ---- mail in

    def collect(self, agent):
        """Read everything in one agent's outbox, oldest first."""
        for path in sorted(agent.outbox.glob("*.json"), key=lambda p: p.stat().st_mtime):
            try:
                envelope = json.loads(path.read_text())
            except (OSError, ValueError):
                log(self.db, agent.id, "message_rejected", reason="unreadable", file=path.name)
            else:
                self.accept(agent, envelope)
            path.unlink(missing_ok=True)  # recorded first, then removed

    def accept(self, sender, envelope):
        to = envelope.get("to")
        reason = (
            "no such teammate" if to not in self.agents else
            "can't message yourself" if to == sender.id else
            "empty" if not str(envelope.get("text") or "").strip() else
            f"more than {MAX_SENDS} messages in one turn" if sender.sends >= MAX_SENDS else None)
        if reason:
            log(self.db, sender.id, "message_rejected", to=to, reason=reason)
            return
        try:
            cur = self.db.execute(
                "insert into messages (ts, sender, recipient, client_id, text, expect_reply, in_reply_to)"
                " values (?, ?, ?, ?, ?, ?, ?)",
                (time.time(), sender.id, to, envelope.get("id"), envelope["text"],
                 bool(envelope.get("expect_reply")), envelope.get("in_reply_to")))
        except sqlite3.IntegrityError:
            return  # seen it already
        sender.sends += 1
        message = {"id": cur.lastrowid, "from": sender.id, "to": to, "text": envelope["text"],
                   "expect_reply": bool(envelope.get("expect_reply")), "kind": "message",
                   "in_reply_to": self.answers(sender.id, to, envelope.get("in_reply_to"))}
        # Don't wake them: only for a note nobody has to act on. A request, or a
        # reply to someone waiting, always wakes.
        message["wake"] = envelope.get("wake", True) is not False or message["expect_reply"] or bool(message["in_reply_to"])
        log(self.db, sender.id, "message", msg=message["id"], to=to, text=message["text"],
            expect_reply=message["expect_reply"], in_reply_to=message["in_reply_to"], wake=message["wake"])
        if message["in_reply_to"]:
            self.requests.pop(message["in_reply_to"])
            log(self.db, to, "completion", request=message["in_reply_to"], by=sender.id, how="reply",
                message=message["id"])
        if message["expect_reply"]:
            self.requests[message["id"]] = (sender.id, to)
        self.deliver(message)

    def answers(self, sender, to, said):
        """Which open request of `to`'s this message answers, if any.

        In the turn that shows B a request from A, B's next message to A is the
        reply, whether or not B remembered to say in_reply_to."""
        if said in self.requests and self.requests[said] == (to, sender):
            return said
        handling = self.agents[sender].handling
        return next((r for r in handling if self.requests.get(r) == (to, sender)), None)

    def deliver(self, message):
        recipient = self.agents[message["to"]]
        if recipient.state in ("done", "failed"):
            log(self.db, message["from"], "undeliverable", message=message["id"], to=recipient.id,
                reason=recipient.state)
            if message["kind"] == "message" and message["expect_reply"]:
                self.complete(message["id"], "failure", f"{recipient.id} has {recipient.state}")
            return
        recipient.inbox.append(message)
        self.changed.set()

    def complete(self, request, how, why):
        """Settle a request that won't get a reply: tell whoever asked."""
        asker, asked = self.requests.pop(request)
        log(self.db, asker, "completion", request=request, by=asked, how=how, why=why)
        notice = {"id": None, "from": asked, "to": asker, "kind": how, "request": request, "text": why, "wake": True}
        if self.agents[asker].state not in ("done", "failed"):
            self.agents[asker].inbox.append(notice)
            self.changed.set()

    def publish(self):
        """Write who is busy, for mailbox.py to tell senders. Renamed into place: never half-written."""
        status = {a.id: {"state": a.state, "queued": len(a.inbox)} for a in self.agents.values()}
        path = next(iter(self.agents.values())).status
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(status))
        temp.replace(path)

    # ---- turns

    def wake_text(self, agent, batch):
        lines = ["New messages (from the harness; lines starting with │ are your teammates' words)", ""]
        for m in batch:
            if m["kind"] == "message":
                note = (f" - answering your [{m['in_reply_to']}]" if m["in_reply_to"] else "") + (
                    f" - expects a reply (in_reply_to={m['id']})" if m["expect_reply"] else "") + (
                    "" if m["wake"] else " - a note, no action needed")
                lines.append(f"[{m['id']}] from {m['from']}{note}:")
                lines += [f"│ {line}" for line in m["text"].splitlines()]
            elif m["kind"] == "receipt":
                lines.append(f"· {m['from']} ended its turn without replying to your [{m['request']}].")
            else:
                lines.append(f"· your [{m['request']}] to {m['from']} failed: {m['text']}.")
            lines.append("")
        owed = [f"[{r}] {to}" for r, (asker, to) in self.requests.items() if asker == agent.id]
        if owed:
            lines += ["Still waiting on replies to: " + ", ".join(owed), ""]
        lines.append("Continue your work. If you need more input from a teammate, end your turn.")
        return "\n".join(lines)

    def start_turn(self, agent, text, batch):
        agent.state, agent.sends = "busy", 0
        self.publish()
        agent.turns += 1
        agent.handling = [m["id"] for m in batch if m["kind"] == "message" and m["expect_reply"]]
        log(self.db, agent.id, "turn_start", turn=agent.turns,
            messages=[m["id"] for m in batch if m["id"]], notices=[m["request"] for m in batch if not m["id"]])
        task = asyncio.create_task(self.turn(agent, text))
        self.turns.add(task)
        task.add_done_callback(self.turns.discard)

    async def turn(self, agent, text):
        try:
            result = await asyncio.wait_for(agent.prompt(text), TURN_TIMEOUT)
        except Exception as failure:  # noqa: BLE001 - one broken agent doesn't end the swarm
            agent.flush()
            why = "timed out" if isinstance(failure, TimeoutError) else f"{type(failure).__name__}: {failure}"
            self.collect(agent)  # what it sent before failing still counts
            self.fail(agent, why)
        else:
            self.collect(agent)  # sends made just before the turn ended: before anything else
            log(self.db, agent.id, "turn_end", turn=agent.turns, stop=result.get("stopReason"), tokens=agent.tokens)
            for request in agent.handling:
                if request in self.requests:
                    self.complete(request, "receipt", f"{agent.id} ended its turn without replying")
            agent.state = "idle"
        agent.handling = []
        self.changed.set()

    def fail(self, agent, why):
        agent.state = "failed"
        log(self.db, agent.id, "agent_error", error=why)
        for request, (_, asked) in list(self.requests.items()):
            if asked == agent.id:
                self.complete(request, "failure", f"{agent.id} failed ({why})")
        agent.inbox.clear()

    # ---- the whole run

    async def run(self):
        async def open_one(agent):
            log(self.db, agent.id, "agent_start", model=agent.spec["model"], command=agent.spec["command"])
            try:
                await agent.open()
            except Exception as failure:  # noqa: BLE001
                self.fail(agent, f"{type(failure).__name__}: {failure}")
            else:
                self.start_turn(agent, agent.spec["prompt"], [])

        await asyncio.gather(*(open_one(a) for a in self.agents.values()))
        while True:
            for agent in self.agents.values():
                self.collect(agent)
            for agent in self.agents.values():
                if agent.state == "idle" and any(m["wake"] for m in agent.inbox):
                    if agent.turns >= MAX_TURNS:
                        self.fail(agent, f"reached {MAX_TURNS} turns")
                        continue
                    batch, agent.inbox = agent.inbox, []
                    self.start_turn(agent, self.wake_text(agent, batch), batch)
            busy = any(a.state in ("starting", "busy") for a in self.agents.values())
            mail = any(m["wake"] for a in self.agents.values() if a.state == "idle" for m in a.inbox)
            if not busy and not mail and not any(any(a.outbox.glob("*.json")) for a in self.agents.values()):
                return  # quiescent: nobody working, nothing to deliver
            self.publish()
            self.changed.clear()
            try:
                await asyncio.wait_for(self.changed.wait(), 0.5)  # a turn ended, or check outboxes again
            except TimeoutError:
                pass

    async def close(self):
        for agent in self.agents.values():
            if agent.inbox:
                log(self.db, agent.id, "unread", messages=[m["id"] for m in agent.inbox if m["id"]])
        for task in self.turns:
            task.cancel()
        for agent in self.agents.values():
            if agent.state != "failed":
                agent.state = "done"
                log(self.db, agent.id, "agent_done", stop="quiescent", turns=agent.turns, tokens=agent.tokens)
            await agent.close()
        self.publish()


async def run_swarm(run_id):
    run = RUNS / run_id
    swarm = json.loads((run / "swarm.json").read_text())
    db = open_db(run_id)
    (run / "harness.pid").write_text(str(os.getpid()))
    log(db, None, "run_start", name=swarm["name"], goal=swarm["goal"],
        agents=[a["id"] for a in swarm["agents"]])

    office = PostOffice(run, swarm, db)
    main = asyncio.create_task(office.run())
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, main.cancel)
    stopped = False
    try:
        await main
    except asyncio.CancelledError:
        stopped = True
    await office.close()
    for agent in office.agents.values():  # anything still alive after a stop
        if getattr(agent, "proc", None) and agent.proc.returncode is None:
            agent.proc.kill()
    log(db, None, "run_done", stopped=stopped, outcome="stopped" if stopped else "quiescent")


# ---------------------------------------------------------------- views

COLORS = [36, 33, 35, 32, 34, 91, 96, 93]


def events_after(db, last, agent=None):
    query = "select id, agent, type, data from events where id > ?"
    args = [last]
    if agent:
        query += " and (agent = ? or agent is null)"
        args.append(agent)
    return db.execute(query + " order by id", args).fetchall()


def watch(run_id, agent=None):
    """Print the run's events as they arrive. Ends when the run does."""
    path = RUNS / run_id / "events.db"
    if not (RUNS / run_id).exists():
        sys.exit(f"no run named {run_id}")
    if not path.exists():
        print("waiting for the supervisor to start it (is `uv run swarm.py up` running?)")
    while not path.exists():
        time.sleep(0.5)

    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    color, last, blank = {}, 0, {}
    while True:
        for event_id, who, type_, data in events_after(db, last, agent):
            last = event_id
            data = json.loads(data)
            if type_ == "run_start":
                for i, name in enumerate(data["agents"]):
                    color[name] = COLORS[i % len(COLORS)]
            line = describe(type_, data)
            if line is None:
                continue
            if type_ == "text" and not line.strip() and blank.get(who, True):
                continue  # no runs of empty lines, and none right after a tool call
            blank[who] = type_ != "text" or not line.strip()
            tag = f"\033[1;{color.get(who, 37)}m[{who or 'harness'}]\033[0m"
            for part in line.split("\n"):
                print(f"{tag} {part}", flush=True)
            if type_ == "run_done":
                return
        time.sleep(0.3)


def describe(type_, data):
    """One event as text for a terminal. None: not worth a line."""
    if type_ == "run_start":
        return f"{data['name']}: {len(data['agents'])} agents · {data['goal']}"
    if type_ == "agent_start":
        return f"\033[2mstarted · {data['model']}\033[0m"
    if type_ == "text":
        return data["text"]
    if type_ == "tool_call":
        return f"\033[2m→ {data['title']}\033[0m"
    if type_ == "tool_result" and data["status"] == "failed":
        return f"\033[31m✗ {data['output'].splitlines()[0] if data['output'] else 'failed'}\033[0m"
    if type_ == "permission":
        return f"\033[33m? {data['title']} → {data['decision']}\033[0m"
    if type_ == "message":
        to = f"→ {data['to']}" + (f" (re [{data['in_reply_to']}])" if data.get("in_reply_to") else "")
        ask = " · expects a reply" if data.get("expect_reply") else "" if data.get("wake", True) else " · note (no wake)"
        return f"\033[1;36m✉ [{data['msg']}] {to}{ask}\033[0m\n" + "\n".join("  │ " + t for t in data["text"].splitlines())
    if type_ == "message_rejected":
        return f"\033[31m✉ rejected (to {data.get('to')}): {data['reason']}\033[0m"
    if type_ == "completion" and data["how"] != "reply":
        return f"\033[33m· [{data['request']}] {data['how']}: {data['why']}\033[0m"
    if type_ == "turn_start" and data["turn"] > 1:
        woke = ", ".join(f"[{m}]" for m in data["messages"]) or "a notice"
        return f"\033[1m⏰ woken by {woke} (turn {data['turn']})\033[0m"
    if type_ == "turn_end":
        return f"\033[2m… ended turn {data['turn']} · {data['tokens'] or 0:,} tokens · sleeping\033[0m"
    if type_ == "agent_done":
        return f"\033[1mdone ({data['stop']}) · {data.get('turns', 1)} turns · {data['tokens'] or 0:,} tokens\033[0m"
    if type_ == "agent_error":
        return f"\033[31merror: {data['error']}\033[0m"
    if type_ == "run_done":
        return "stopped" if data["stopped"] else "quiescent: nobody working, no mail left"
    return None


def status(run_id):
    path = RUNS / run_id / "events.db"
    if not path.exists():
        return "waiting"
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    types = [t for (t,) in db.execute("select type from events")]
    if "run_done" in types:
        return "finished"
    done = types.count("agent_done") + types.count("agent_error")
    return f"running ({done}/{types.count('agent_start')} agents done)"


def ls():
    for run in sorted(RUNS.glob("*/"), key=lambda p: p.stat().st_mtime):
        print(f"{run.name:40} {status(run.name)}")


def stop(run_id):
    pid = RUNS / run_id / "harness.pid"
    if not pid.exists():
        sys.exit(f"{run_id} isn't running")
    os.kill(int(pid.read_text()), signal.SIGTERM)
    print(f"stopping {run_id}")


# ---------------------------------------------------------------- the CLI

def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("up").add_argument("--port", type=int, default=8642)
    p = commands.add_parser("launch")
    p.add_argument("file")
    p.add_argument("--max-agents", type=int, default=Caps().max_agents)
    p.add_argument("--max-tokens", type=int, default=Caps().max_total_tokens)
    p = commands.add_parser("watch")
    p.add_argument("id")
    p.add_argument("--agent", help="only this agent")
    commands.add_parser("ls")
    commands.add_parser("stop").add_argument("id")
    commands.add_parser("run").add_argument("id")  # what the supervisor starts
    args = parser.parse_args()

    if args.command == "up":
        try:
            up(args.port)
        except KeyboardInterrupt:
            print("\nsupervisor down (running swarms keep going)")
    elif args.command == "launch":
        try:
            run_id = launch(args.file, Caps(max_agents=args.max_agents, max_total_tokens=args.max_tokens))
        except (ValidationError, ValueError) as broken:
            sys.exit(f"not launched:\n{broken}")
        print(run_id)
        url = supervisor_url()
        if url:
            print(f"follow it: {url}/#/run/{run_id}", file=sys.stderr)
        else:
            print("note: no supervisor is running. Start one with `uv run swarm.py up`.", file=sys.stderr)
        print(f"or in the terminal: uv run swarm.py watch {run_id}", file=sys.stderr)
    elif args.command == "watch":
        try:
            watch(args.id, args.agent)
        except KeyboardInterrupt:
            pass
    elif args.command == "ls":
        ls()
    elif args.command == "stop":
        stop(args.id)
    elif args.command == "run":
        asyncio.run(run_swarm(args.id))


if __name__ == "__main__":
    main()
