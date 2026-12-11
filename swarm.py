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

from config import Caps, grants, load, starters, total_budget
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
    can = frozen["grants"] = grants(config)  # what each agent may actually do, expanded once
    frozen["start"] = starters(config)
    frozen["budget_tokens"] = total_budget(config)  # the whole swarm's
    for agent, spec in zip(config.agents, frozen["agents"]):
        if agent.prompt_file:
            spec["prompt"] = (path.parent / agent.prompt_file).read_text()
            spec["prompt_file"] = None
        spec["prompt"] = spec["prompt"].rstrip() + "\n\n" + where_things_are(config, run, agent.id)
        (run / "agents" / agent.id).mkdir(parents=True)
        if Path(agent.command[0]).name == "neuralcode":
            # neural-code may write only inside its own folder; this lets it write the
            # shared folders its policies allow (its permission check and its OS sandbox
            # both read it). The file lives outside the agent's folder, so it can't edit it.
            folders = [str(run / "shared" / name) for name in can[agent.id]["write"]]
            settings = run / "settings" / f"{agent.id}.json"
            settings.parent.mkdir(exist_ok=True)
            settings.write_text(json.dumps(
                {"permissions": {"write_paths": folders}, "sandbox": {"write_paths": folders}}, indent=2))
            # Its own neural-code home, inside the run: no skills, settings or sessions
            # of yours leak in, and its sessions stay with the run. (Keys come in
            # through the environment - see agent_env - and are never written here.)
            home = run / "homes" / agent.id
            home.mkdir(parents=True)
            spec["command"] = [*agent.command, "--settings", str(settings), "--home", str(home)]
    (run / "swarm.json").write_text(json.dumps(frozen, indent=2))

    REQUESTS.mkdir(parents=True, exist_ok=True)
    (REQUESTS / f"{run_id}.json").write_text(json.dumps({"id": run_id}))
    return run_id


def where_things_are(config, run, me):
    """The part of every prompt the harness writes: where things are, and who you may talk to."""
    can, start = grants(config), starters(config)
    others = [a.id for a in config.agents if a.id != me]
    lines = ["## Where things are (added by the harness)", "",
             f"You are `{me}`. Your folder is {run / 'agents' / me}/ - your working directory. Keep your own work there.",
             "", "Your teammates. You can read their folders, not write in them:"]
    lines += [f"- `{o}`: {run / 'agents' / o}/" for o in others]
    if config.swarm.shared:
        lines += ["", "Shared folders - everyone can read them:"]
        lines += [f"- {run / 'shared' / name}/" + (" (you can write here)" if name in can[me]["write"] else " (read only for you)")
                  for name in config.swarm.shared]
    if len(start) == len(config.agents):
        lines += ["", "Everyone started when you did, so a teammate's file may not exist yet."]
    else:
        asleep = [o for o in others if o not in start]
        lines += ["", f"At the start only {', '.join(f'`{s}`' for s in start)} began working. The others "
                  f"({', '.join(f'`{o}`' for o in asleep)}) start the first time someone messages them."]
    may = can[me]["send"]
    lines += ["", "## Talking to teammates", "",
              "Use the send_message tool. To wait for a teammate, END YOUR TURN: you'll be woken when a",
              "message arrives, in this same conversation. Don't poll, sleep or keep checking folders.",
              "When you need an answer, send with expect_reply=true. When you answer a message, set",
              "in_reply_to to its number. Say what you decided, why, and which file to read."]
    if len(may) < len(others):
        lines += ["", ("You may start a conversation with: " + ", ".join(f"`{m}`" for m in may) + ".") if may
                  else "You don't start conversations.",
                  "You can always reply to a teammate who messages you (once per message: in the turn you read it, or later for a request you haven't answered yet)."]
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
STARTUP_TIMEOUT = 120  # seconds to start a process and open its session
GRACE = 10  # seconds an agent over budget gets to stop before it is killed


def prices(models):
    """$ per token for each model, from OpenRouter's public list. {} if it can't be had.

    Asked by the harness when a run starts (launch may run in a sandbox with no network).
    Only an estimate: real bills can differ (caching, provider routing)."""
    import urllib.request

    try:
        with urllib.request.urlopen("https://openrouter.ai/api/v1/models", timeout=5) as answer:
            listing = json.load(answer)["data"]
    except Exception:  # noqa: BLE001 - no prices is fine, we just show tokens
        return {}
    found = {}
    for model in listing:
        if model["id"] in models:
            p = model.get("pricing", {})
            found[model["id"]] = {"prompt": float(p.get("prompt") or 0), "completion": float(p.get("completion") or 0),
                                  "cached": float(p.get("input_cache_read") or p.get("prompt") or 0)}
    return found


def cost(usage, price):
    """Dollars for neural-code's cumulative session usage, at one model's prices."""
    if not usage or not price:
        return 0.0
    cached = usage.get("cached_tokens") or 0
    return ((usage.get("prompt_tokens", 0) - cached) * price["prompt"] + cached * price["cached"]
            + usage.get("completion_tokens", 0) * price["completion"])


def agent_env(keys=False):
    """Our environment minus our own virtualenv (an agent's `python` is the user's, not the
    harness's). For neural-code, also its keys from your own home, since each agent gets an empty one."""
    env_file = Path(os.environ.get("NEURALCODE_HOME", Path.home() / ".agents")).expanduser() / "env"
    from_file = {}
    if keys and env_file.is_file():
        for line in env_file.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                from_file[key.strip()] = value.strip()
    env = {**from_file, **{k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "VIRTUAL_ENV_PROMPT")}}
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
        self.state = "starting"  # or dormant (not started yet) -> idle <-> busy, and finally done or failed
        self.inbox = []  # delivered, not yet shown to the agent
        self.turns = 0
        self.handling = []  # requests (expect_reply) shown to it and not yet settled: it owes replies
        self.may_reply = {}  # message id -> sender: what it may answer this turn, each once
        self.sends = 0  # messages sent in this turn
        # budget: tokens are neural-code's session totals (prompt + completion), across every turn
        self.budget = spec.get("budget_tokens") or 0
        self.price = None  # $ per token, if known
        self.usage = {}
        self.cost = 0.0
        self.warned = self.exhausted = False
        self.cut = ""  # why it was stopped for budget: its own, or the swarm's
        self.on_tokens = lambda: None  # the post office checks the budget on every update

    async def open(self):
        command = [arg.replace("{model}", self.spec["model"]) for arg in self.spec["command"]]
        self.proc = await asyncio.create_subprocess_exec(
            *command, cwd=self.cwd,
            env={**agent_env(keys=Path(command[0]).name == "neuralcode"), "MODEL": self.spec["model"]},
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
        try:
            await self.read_lines()
        finally:  # however reading ends, nobody waits forever for an answer
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(RuntimeError("agent exited"))
            self.pending.clear()

    async def read_lines(self):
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
            self.usage, self.cost = session or self.usage, cost(session, self.price) if session else self.cost
            log(self.db, self.id, "usage", used=update.get("used"), session=meta.get("session_usage"),
                cost=round(self.cost, 6))
            self.on_tokens()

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

    Who may message whom comes from the swarm's policies (expanded at launch
    into swarm.json "grants"). On top of that, every message shown to an agent
    may be answered once - like a stateful firewall letting the reply back in.
    A note, in the turn it's read; a request, until it's answered. An agent that
    ends its turn without answering is reported to the asker (a receipt) - unless
    it is waiting on someone itself, so A asks B, B asks C, C answers, B answers A. Agents not in swarm.start stay dormant: no process, no
    session, until their first message.
    """

    def __init__(self, run, swarm, db, price_list=None):
        self.db = db
        team = [spec["id"] for spec in swarm["agents"]]
        self.agents = {spec["id"]: Agent(spec, run, db, team) for spec in swarm["agents"]}
        everyone = {i: {"send": [t for t in team if t != i], "write": []} for i in team}
        self.grants = swarm["grants"] if "grants" in swarm else everyone  # runs from before policies: everyone
        self.start = swarm.get("start") or team
        for agent in self.agents.values():
            agent.price = (price_list or {}).get(agent.spec["model"])
            agent.on_tokens = lambda agent=agent: self.check_budget(agent)
            if agent.id not in self.start:
                agent.state = "dormant"
        self.requests = {}  # message id -> (from, to): answers still owed
        self.budget = swarm.get("budget_tokens") or sum(a.budget for a in self.agents.values())
        self.warned = self.halted = False  # the whole swarm: 80% used / out of budget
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
            "sent after it was stopped" if sender.state == "failed" else
            "sent after the budget ran out" if sender.exhausted else
            "no such teammate" if to not in self.agents else
            "can't message yourself" if to == sender.id else
            "empty" if not str(envelope.get("text") or "").strip() else
            f"more than {MAX_SENDS} messages in one turn" if sender.sends >= MAX_SENDS else None)
        if not reason and self.db.execute("select 1 from messages where sender = ? and client_id = ?",
                                          (sender.id, envelope.get("id"))).fetchone():
            return  # seen it already
        may_start = not reason and to in self.grants[sender.id]["send"]
        answering = None
        if not reason:
            answering, reason = self.reply_to(sender, to, envelope.get("in_reply_to"), may_start)
        if not reason and answering is None and not may_start:
            reason = f"{sender.id}'s policies don't let it start a conversation with {to}"
        if reason:
            log(self.db, sender.id, "message_rejected", to=to, reason=reason)
            return
        if answering is not None:
            del sender.may_reply[answering]  # one reply per message
        # A reply-only agent can answer, but not ask back: that would be starting a conversation.
        ask = bool(envelope.get("expect_reply")) and (may_start or answering is None)
        cur = self.db.execute(
            "insert into messages (ts, sender, recipient, client_id, text, expect_reply, in_reply_to)"
            " values (?, ?, ?, ?, ?, ?, ?)",
            (time.time(), sender.id, to, envelope.get("id"), envelope["text"], ask, answering))
        sender.sends += 1
        message = {"id": cur.lastrowid, "from": sender.id, "to": to, "text": envelope["text"],
                   "expect_reply": ask, "kind": "message", "in_reply_to": answering}
        # Don't wake them: only for a note nobody has to act on. A request, or a
        # reply, always wakes.
        message["wake"] = envelope.get("wake", True) is not False or ask or answering is not None
        log(self.db, sender.id, "message", msg=message["id"], to=to, text=message["text"],
            expect_reply=ask, in_reply_to=answering, wake=message["wake"])
        settles = [answering] if answering is not None else []
        if answering is not None and envelope.get("in_reply_to") is None:
            settles += [r for r in sender.handling if r != answering and self.requests.get(r) == (to, sender.id)]
        for request in settles:
            if self.requests.get(request) == (to, sender.id):
                self.requests.pop(request)
                sender.may_reply.pop(request, None)
                log(self.db, to, "completion", request=request, by=sender.id, how="reply", message=message["id"])
        if ask:
            self.requests[message["id"]] = (sender.id, to)
        self.deliver(message)
        if ask or settles:
            self.publish()  # who is waiting on whom changed

    def reply_to(self, sender, to, said, may_start):
        """Which message this one answers: one shown to `sender` this turn, or a request it still owes.

        Returns (message id or None, reason to refuse or None). The same answer
        decides both whether a reply-only agent may send it and which request it
        settles. Without in_reply_to, it is inferred only when there's no doubt."""
        rights = sender.may_reply  # message id -> who sent it
        if said is not None:
            if rights.get(said) == to:
                return said, None
            if may_start:
                return None, None  # an old or wrong number: still a message, just not a reply
            return None, f"[{said}] isn't a message from {to} that {sender.id} can still answer"
        mine = [m for m, frm in rights.items() if frm == to]
        asked = [m for m in mine if self.requests.get(m) == (to, sender.id)]
        if len(mine) == 1:
            return mine[0], None
        if asked:
            return min(asked), None  # several requests from them: a reply with no number answers them all
        if mine and not may_start:
            return None, f"several messages from {to} this turn: say which one with in_reply_to"
        return None, None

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
        self.publish()
        if self.agents[asker].state not in ("done", "failed"):
            self.agents[asker].inbox.append(notice)
            self.changed.set()

    def publish(self):
        """Write who is busy, for mailbox.py to tell senders. Renamed into place: never half-written."""
        status = {a.id: {"state": a.state, "queued": len(a.inbox), "may_send": self.grants[a.id]["send"],
                         "may_reply": sorted(set(a.may_reply.values())),
                         "waiting_on": sorted({to for asker, to in self.requests.values() if asker == a.id})}
                  for a in self.agents.values()}
        path = next(iter(self.agents.values())).status
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(status))
        temp.replace(path)

    # ---- budgets

    def spent(self):
        return sum(a.tokens for a in self.agents.values())

    def check_budget(self, agent):
        """Called on every usage update. At 80%: a warning in the next prompt. At 100%: stop.

        Two limits: the agent's own, and the whole swarm's. Out of its own budget, one agent
        stops; out of the swarm's, everyone does and no new turn starts."""
        if agent.budget and not agent.exhausted:
            if agent.tokens >= agent.budget:
                log(self.db, agent.id, "budget_exhausted", tokens=agent.tokens, budget=agent.budget)
                self.cut_off(agent, f"out of budget ({agent.tokens:,} of {agent.budget:,} tokens)")
            elif not agent.warned and agent.tokens >= 0.8 * agent.budget:
                agent.warned = True
                log(self.db, agent.id, "budget_warning", tokens=agent.tokens, budget=agent.budget)
        spent = self.spent()
        if self.budget and not self.halted:
            if spent >= self.budget:
                self.halted = True
                log(self.db, None, "swarm_budget_exhausted", tokens=spent, budget=self.budget)
                for other in self.agents.values():
                    if not other.exhausted:
                        self.cut_off(other, f"the swarm ran out of budget ({spent:,} of {self.budget:,} tokens)")
                self.changed.set()
            elif not self.warned and spent >= 0.8 * self.budget:
                self.warned = True
                log(self.db, None, "swarm_budget_warning", tokens=spent, budget=self.budget)

    def cut_off(self, agent, why):
        """Stop an agent for budget. What it sent before still goes; anything after is refused."""
        self.collect(agent)
        agent.exhausted, agent.cut = True, why
        if agent.state == "busy" and getattr(agent, "session", None):
            agent.send({"method": "session/cancel", "params": {"sessionId": agent.session}})
            proc = agent.proc
            asyncio.get_running_loop().call_later(GRACE, lambda: proc.returncode is None and proc.kill())

    def budget_line(self, agent):
        lines = []
        if agent.budget:
            line = f"Budget: {agent.tokens:,} of your {agent.budget:,} tokens used ({100 * agent.tokens // agent.budget}%)."
            if agent.warned:
                line += " You're close to your limit: finish your part now, or hand it off, before you are stopped."
            lines.append(line)
        if self.budget:
            spent = self.spent()
            line = f"The whole swarm: {spent:,} of {self.budget:,} tokens used ({100 * spent // self.budget}%)."
            if self.warned:
                line += " The team is close to its limit: wrap up now; everyone stops when it runs out."
            lines.append(line)
        return lines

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
        waiting = [f"[{r}] {to}" for r, (asker, to) in self.requests.items() if asker == agent.id]
        if waiting:
            lines += ["Still waiting on replies to: " + ", ".join(waiting), ""]
        new = {m["id"] for m in batch}
        owed = [f"[{r}] {self.requests[r][0]}" for r in agent.handling if r in self.requests and r not in new]
        if owed:
            lines += ["You still owe a reply to: " + ", ".join(owed) + " (use in_reply_to)", ""]
        lines += self.budget_line(agent)
        lines.append("Continue your work. If you need more input from a teammate, end your turn.")
        return "\n".join(lines)

    def start_turn(self, agent, text, batch):
        agent.state, agent.sends = "busy", 0
        agent.turns += 1
        # Requests it still owes from earlier turns stay answerable: it may have asked
        # someone else first (A asks B, B asks C, C answers, B answers A).
        agent.handling = [r for r in agent.handling if r in self.requests] + [
            m["id"] for m in batch if m["kind"] == "message" and m["expect_reply"]]
        agent.may_reply = {r: self.requests[r][0] for r in agent.handling if r in self.requests}
        agent.may_reply |= {m["id"]: m["from"] for m in batch if m["kind"] == "message"}
        self.publish()
        log(self.db, agent.id, "turn_start", turn=agent.turns,
            messages=[m["id"] for m in batch if m["id"]], notices=[m["request"] for m in batch if not m["id"]])
        task = asyncio.create_task(self.turn(agent, text))
        self.turns.add(task)
        task.add_done_callback(self.turns.discard)

    async def turn(self, agent, text):
        why = None
        try:
            result = await asyncio.wait_for(agent.prompt(text), TURN_TIMEOUT)
        except Exception as failure:  # noqa: BLE001 - one broken agent doesn't end the swarm
            agent.flush()
            why = "timed out" if isinstance(failure, TimeoutError) else f"{type(failure).__name__}: {failure}"
        self.collect(agent)  # what it sent before the turn ended counts - before anything else
        if agent.exhausted:
            why = agent.cut
        if why:
            self.fail(agent, why)  # fails every request still owed by it
        else:
            log(self.db, agent.id, "turn_end", turn=agent.turns, stop=result.get("stopReason"), tokens=agent.tokens,
                cost=round(agent.cost, 6))
            # A request it hasn't answered: if it is waiting on someone itself, it's
            # probably finding out - the request stays open. If not, the asker is told.
            # Unread mail counts too: an answer may have come in during this turn.
            waiting = bool(agent.inbox) or any(asker == agent.id for asker, _ in self.requests.values())
            for request in agent.handling:
                if request in self.requests and not waiting:
                    self.complete(request, "receipt", f"{agent.id} ended its turn without replying")
            agent.handling = [r for r in agent.handling if r in self.requests]
            agent.state = "idle"
        agent.may_reply = {}  # notes are answerable in the turn they're seen; owed requests carry over
        if agent.state == "failed":
            agent.handling = []
        self.changed.set()

    def fail(self, agent, why):
        if agent.state == "failed":
            return
        agent.state = "failed"
        if getattr(agent, "proc", None) and agent.proc.returncode is None:
            asyncio.get_running_loop().call_later(GRACE, lambda p=agent.proc: p.returncode is None and p.kill())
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
                await asyncio.wait_for(agent.open(), STARTUP_TIMEOUT)
            except Exception as failure:  # noqa: BLE001
                self.fail(agent, f"didn't start: {type(failure).__name__}: {failure}")
            else:
                self.start_turn(agent, agent.spec["prompt"] + "\n\n" + "\n".join(self.budget_line(agent)), [])

        await asyncio.gather(*(open_one(a) for a in self.agents.values() if a.id in self.start))
        while True:
            for agent in self.agents.values():
                self.collect(agent)
            for agent in self.agents.values():
                if self.halted:
                    break  # out of budget: no new turns, only waiting for the running ones to stop
                if agent.state == "dormant" and any(m["wake"] for m in agent.inbox):
                    batch, agent.inbox = agent.inbox, []
                    agent.state = "starting"
                    task = asyncio.create_task(self.first_wake(agent, batch))
                    self.turns.add(task)
                    task.add_done_callback(self.turns.discard)
                if agent.state == "idle" and any(m["wake"] for m in agent.inbox):
                    if agent.turns >= MAX_TURNS:
                        self.fail(agent, f"reached {MAX_TURNS} turns")
                        continue
                    batch, agent.inbox = agent.inbox, []
                    self.start_turn(agent, self.wake_text(agent, batch), batch)
            busy = any(a.state in ("starting", "busy") for a in self.agents.values())
            mail = any(m["wake"] for a in self.agents.values() if a.state in ("idle", "dormant") for m in a.inbox)
            if self.halted and not busy:
                return  # out of budget, and everyone has stopped
            if not busy and not mail and not any(any(a.outbox.glob("*.json")) for a in self.agents.values()):
                return  # quiescent: nobody working, nothing to deliver
            self.publish()
            self.changed.clear()
            try:
                await asyncio.wait_for(self.changed.wait(), 0.5)  # a turn ended, or check outboxes again
            except TimeoutError:
                pass

    async def first_wake(self, agent, batch):
        """A dormant agent's first mail: start it, and give it its role and the mail together."""
        log(self.db, agent.id, "agent_start", model=agent.spec["model"], command=agent.spec["command"])
        try:
            await asyncio.wait_for(agent.open(), STARTUP_TIMEOUT)
            self.start_turn(agent, agent.spec["prompt"] + "\n\n" + self.wake_text(agent, batch), batch)
        except Exception as failure:  # noqa: BLE001 - whatever breaks, it must not stay "starting"
            agent.inbox = batch + agent.inbox
            self.fail(agent, f"didn't start: {type(failure).__name__}: {failure}")
            self.changed.set()

    async def close(self):
        for agent in self.agents.values():
            if agent.inbox:
                log(self.db, agent.id, "unread", messages=[m["id"] for m in agent.inbox if m["id"]])
        for task in self.turns:
            task.cancel()
        for agent in self.agents.values():
            if agent.state == "dormant":
                log(self.db, agent.id, "agent_done", stop="never started", turns=0, tokens=0)
                agent.state = "done"
            elif agent.state != "failed":
                agent.state = "done"
                log(self.db, agent.id, "agent_done", stop="out of budget" if agent.exhausted else "quiescent",
                    turns=agent.turns, tokens=agent.tokens, cost=round(agent.cost, 6))
            await agent.close()
        self.publish()


async def run_swarm(run_id):
    run = RUNS / run_id
    swarm = json.loads((run / "swarm.json").read_text())
    db = open_db(run_id)
    (run / "harness.pid").write_text(str(os.getpid()))
    log(db, None, "run_start", name=swarm["name"], goal=swarm["goal"],
        agents=[a["id"] for a in swarm["agents"]])

    price_list = prices({a["model"] for a in swarm["agents"]})
    log(db, None, "prices", models=price_list)
    office = PostOffice(run, swarm, db, price_list)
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
    spent = sum(a.cost for a in office.agents.values())
    outcome = "stopped" if stopped else "out of budget" if office.halted else "quiescent"
    log(db, None, "run_done", stopped=stopped, outcome=outcome,
        tokens=sum(a.tokens for a in office.agents.values()), cost=round(spent, 6))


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
    if type_ == "swarm_budget_warning":
        return f"\033[33m⚠ the swarm has used 80% of its budget ({data['tokens']:,} of {data['budget']:,} tokens)\033[0m"
    if type_ == "swarm_budget_exhausted":
        return f"\033[31m■ the swarm is out of budget ({data['tokens']:,} of {data['budget']:,} tokens) - stopping everyone\033[0m"
    if type_ == "budget_warning":
        return f"\033[33m⚠ 80% of budget ({data['tokens']:,} of {data['budget']:,} tokens)\033[0m"
    if type_ == "budget_exhausted":
        return f"\033[31m■ out of budget ({data['tokens']:,} of {data['budget']:,} tokens) - stopped\033[0m"
    if type_ == "turn_end":
        return f"\033[2m… ended turn {data['turn']} · {data['tokens'] or 0:,} tokens · sleeping\033[0m"
    if type_ == "agent_done":
        return f"\033[1mdone ({data['stop']}) · {data.get('turns', 1)} turns · {data['tokens'] or 0:,} tokens\033[0m"
    if type_ == "agent_error":
        return f"\033[31merror: {data['error']}\033[0m"
    if type_ == "run_done":
        spent = f" · {data.get('tokens', 0):,} tokens · ${data['cost']:.3f}" if data.get("cost") else ""
        outcome = data.get("outcome") or ("stopped" if data["stopped"] else "quiescent")
        return {"stopped": "stopped", "out of budget": "out of budget: everyone stopped"}.get(
            outcome, "quiescent: nobody working, no mail left") + spent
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
