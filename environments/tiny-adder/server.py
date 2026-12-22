"""The tiny adder arena: the referee is code, not an agent. The architecture is open, so entries
bring their own model.py.

    environment:
      name: arena
      command: [python3, server.py, --minutes, 45]

Players have two tools. `submit` copies a folder (model.py, tokenizer.json, weights.pt, train.py) into
this environment's own folder in the run, where no agent can reach it, so later changes don't count,
and scores the copy with adder.py on 10,000 fresh random pairs. The entry's code is the agents', so it is
checked first and then runs in its own process, on macOS in a sandbox with no network and no file
writes outside a temp folder of its own. `leaderboard` shows every scored entry and the time left. A team is
the part of an agent's id before the first dash (claude-2 -> claude); it submits only from its own folders.

An agent called `reviewer` is not a player: whenever a team's best entry is one it hasn't seen, it is
woken to read it (`read_entry`, without the team's name) and rule on it (`rule`). A rejected entry
doesn't count. At the deadline submissions close, the reviewer finishes the entries that decide the match
(it has REVIEW_MINUTES), and every agent is told who won: the team with the smaller best entry.

The python that runs this needs torch.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from mcp import args, out, send, serve, show  # noqa: E402

QUALIFY = 99.0  # percent
REVIEWER, REVIEW_MINUTES = "reviewer", 6
FILES = ("model.py", "tokenizer.json", "weights.pt", "train.py")
FENCE = ["sandbox-exec", "-p", '(version 1)(allow default)(deny network*)(deny file-write*)'
         '(allow file-write* (literal "/dev/null") (subpath (param "TMP")))'] if shutil.which("sandbox-exec") else []
TOOLS = [
    {"name": "submit",
     "description": "Submit a model for scoring. The folder must hold model.py, tokenizer.json, weights.pt and train.py. It is copied right "
                    "away (later changes don't count), scored on 10,000 random pairs, and put on the leaderboard "
                    f"(qualified at {QUALIFY:g}% or more). Scoring takes a few seconds.",
     "inputSchema": {"type": "object", "properties": {
         "folder": {"type": "string", "description": "absolute path of a folder of yours or your team's, with model.py, tokenizer.json, weights.pt and train.py"},
         "note": {"type": "string", "maxLength": 200, "description": "optional: shown on the leaderboard, to both teams"}},
         "required": ["folder"]}},
    {"name": "leaderboard",
     "description": "Every scored entry from both teams with the reviewer's rulings, each team's best, and the time left.",
     "inputSchema": {"type": "object", "properties": {}}},
]
REVIEW_TOOLS = [
    {"name": "read_entry", "description": "For the reviewer: an entry's model.py, tokenizer.json, train.py, weights and score.",
     "inputSchema": {"type": "object", "properties": {"entry": {"type": "integer"}}, "required": ["entry"]}},
    {"name": "rule", "description": "For the reviewer: accept or reject an entry. Final; the team is told the reason if it is rejected.",
     "inputSchema": {"type": "object", "properties": {
         "entry": {"type": "integer"}, "accept": {"type": "boolean"},
         "reason": {"type": "string", "maxLength": 1000, "description": "which rule it breaks and where, or why it is fine"}},
         "required": ["entry", "accept", "reason"]}},
]


def team(agent):
    return agent.split("-")[0]


class Arena:
    def __init__(self, folder, agents, minutes):
        self.folder, self.entries, self.tries = folder, [], 0
        self.agents, self.reviewed = [a for a in agents if a != REVIEWER], REVIEWER in agents
        self.deadline, self.closed = time.time() + 60 * minutes, False
        self.result, self.asked = None, set()  # asked: entries the reviewer was woken for
        (folder / "entries").mkdir(exist_ok=True)
        self.lock = threading.Lock()  # an entry being scored at the deadline still counts

    def left(self):
        s = max(0, int(self.deadline - time.time()))
        return "closed" if self.closed else f"{s // 60} min {s % 60} s left"

    def best(self, who):
        ok = [e for e in self.entries if e["team"] == who and e["qualified"] and e["verdict"] != "rejected"]
        return min(ok, key=lambda e: (e["size"], e["n"])) if ok else None

    def ask_review(self):
        """Wake the reviewer for each team's best entry, if it hasn't been ruled on."""
        for t in sorted({team(a) for a in self.agents}) if self.reviewed and not self.result else []:
            b = self.best(t)
            if b and not b["verdict"] and b["n"] not in self.asked:
                self.asked.add(b["n"])
                send(REVIEWER, f"Entry #{b['n']} needs your review: read_entry, then rule.")

    def entry(self, n):
        return next((e for e in self.entries if e["n"] == n), None)

    def read_entry(self, n):
        e = self.entry(n)
        if not e:
            return f"No entry #{n}.", True
        folder = next((self.folder / "entries").glob(f"{n:02d}-*"))
        parts = [f"Entry #{n}: {e['size']} numbers, {e['accuracy']:.2f}%, constants counted: {e['constants'] or 'none'}"]
        parts += [f"=== {f} ===\n{(folder / f).read_text(errors='replace')[:40000]}" for f in ("model.py", "tokenizer.json", "train.py")]
        parts.append(f"=== weights.pt ===\n{e['weights']}")
        text = "\n\n".join(parts)
        for i, t in enumerate(sorted({team(a) for a in self.agents})):  # it judges the entry, not the team
            text = re.sub(rf"{re.escape(t)}(-\d+)?", "team", text, flags=re.I)
        return text, False

    def rule(self, n, accept, reason):
        e = self.entry(n)
        if not e or e["verdict"] or self.result:
            return f"Entry #{n} can't be ruled on (unknown, already ruled on, or the match is over).", True
        e["verdict"], e["reason"] = "accepted" if accept else "rejected", " ".join(str(reason).split())[:1000]
        if not accept:
            send(e["agent"], f"The reviewer rejected entry #{n} ({e['size']} numbers), so it doesn't count: {e['reason']}")
        self.save()
        self.ask_review()
        if self.closed:
            self.finish()
        return f"Entry #{n}: {e['verdict']}.", False

    def submit(self, me, folder, note=""):
        if self.closed:
            return "Submissions are closed.", True
        src = Path(str(folder or "")).expanduser()
        missing = [f for f in FILES if not (src / f).is_file()]
        if not src.is_absolute() or missing:
            return f"Need an absolute path to a folder with {', '.join(FILES)} (missing: {', '.join(missing) or 'path'}).", True
        run = self.folder.resolve().parent
        mine = [run / "shared" / team(me)] + [run / "agents" / a for a in self.agents if team(a) == team(me)]
        if any(not (src / f).resolve().is_relative_to(m) for f in FILES for m in [next(
                (m for m in mine if src.resolve().is_relative_to(m)), run / "nowhere")]):
            return "Submit from your own folder or your team's shared folder.", True
        self.tries += 1
        n = self.tries
        copy = self.folder / "entries" / f"{n:02d}-{me}"
        copy.mkdir()
        for f in FILES:
            shutil.copyfile(src / f, copy / f)
        tmp = (copy / "tmp").resolve()  # torch won't import without a temp folder it can write
        tmp.mkdir()
        fence = [*FENCE, "-D", f"TMP={tmp}"] if FENCE else []
        try:
            done = subprocess.run([*fence, sys.executable, "-B", str(HERE / "adder.py"), str(copy), "--n", "10000", "--json"],
                                  capture_output=True, text=True, timeout=120, check=False, cwd=copy,
                                  env={"TMPDIR": str(tmp)} | {k: os.environ[k] for k in ("PATH", "HOME", "LANG") if k in os.environ})
            got = json.loads(done.stdout.strip().splitlines()[-1])
        except subprocess.TimeoutExpired:
            got = {"refused": "scoring took more than 2 minutes"}
        except (ValueError, IndexError):
            got = {"refused": "it didn't run: " + (done.stderr.strip().splitlines() or ["no output"])[-1]}
        if "refused" in got:
            return f"REFUSED, not on the leaderboard: {got['refused']}", True
        accuracy = 100 * got["right"] / got["n"]
        entry = {"n": n, "time": time.strftime("%H:%M:%S"), "agent": me, "team": team(me), "size": got["size"],
                 "accuracy": accuracy, "qualified": accuracy >= QUALIFY, "note": " ".join(str(note or "").split())[:200],
                 "format": got["format"], "constants": got["constants"], "weights": got["weights"], "verdict": None}
        self.entries.append(entry)
        self.save()
        self.ask_review()
        return (f"Entry #{n}: {entry['size']} numbers, {accuracy:.2f}% -> "
                f"{'QUALIFIED' if entry['qualified'] else f'not qualified (needs {QUALIFY:g}%)'}. {self.left()}."), False

    def board(self):
        teams = sorted({team(a) for a in self.agents})
        lines = [f"Leaderboard ({self.left()}). Smallest qualifying entry (at least {QUALIFY:g}%) per team:"]
        for t in teams:
            b = self.best(t)
            lines.append(f"  {t}: " + (f"#{b['n']} by {b['agent']}, {b['size']} numbers, {b['accuracy']:.2f}%" if b else "nothing yet"))
        lines += ["", "#  | time     | agent    | size | accuracy | qualified | review   | tokens | note"]
        for e in sorted(self.entries, key=lambda e: (not e["qualified"], e["size"], e["n"])):
            lines.append(f"{e['n']:<2} | {e['time']} | {e['agent']:<8} | {e['size']:>4} | {e['accuracy']:6.2f}%  | "
                         f"{'yes' if e['qualified'] else 'no ':<9} | {e['verdict'] or '-':<8} | {e['format'].split(':')[0]} | {e['note']}")
        return "\n".join(lines)

    def close(self):
        with self.lock:
            self.closed = True
            self.finish()
            if self.result:
                return
            for a in self.agents:
                send(a, "TIME'S UP: submissions are closed. Stop working now. The reviewer is finishing; the result follows.")
        time.sleep(60 * REVIEW_MINUTES)
        with self.lock:
            self.finish(force=True)

    def finish(self, force=False):
        """Announce the result, once every team's best entry has been reviewed (or time is out for that)."""
        if self.result or (self.reviewed and not force and any(
                b and not b["verdict"] for b in (self.best(team(a)) for a in self.agents))):
            return
        teams = sorted({team(a) for a in self.agents})
        bests = {t: self.best(t) for t in teams}
        ranked = sorted((b["size"], b["n"], t) for t, b in bests.items() if b)
        tie = len(ranked) > 1 and ranked[0][0] == ranked[1][0]
        result = (f"TIME'S UP. Team {ranked[0][2]} wins with {ranked[0][0]} numbers"
                  + (" (a tie on size: it got there first)." if tie else ".") if ranked else
                  "TIME'S UP. No team has a qualifying entry.")
        result += " " + "; ".join(f"{t}: {b['size'] if b else 'none'}" for t, b in bests.items()) + ". Stop working now."
        self.result = result
        self.save(result)
        for a in self.agents + [REVIEWER] * self.reviewed:
            send(a, result)

    def save(self, result=None):
        (self.folder / "leaderboard.json").write_text(json.dumps({"entries": self.entries, "result": result}, indent=1))
        (self.folder / "leaderboard.txt").write_text(self.board() + ("\n\n" + result if result else "") + "\n")
        show({"entries": [{k: v for k, v in e.items() if k != "weights"} for e in self.entries], "qualify": QUALIFY,
              "teams": sorted({team(a) for a in self.agents}), "deadline": self.deadline, "result": result})


def main():
    a = args(lambda p: p.add_argument("--minutes", type=float, default=45))
    arena = Arena(a.dir, a.agents, a.minutes)
    timer = threading.Timer(60 * a.minutes, arena.close)
    timer.daemon = True
    timer.start()

    def call(me, tool, given):
        if tool == "leaderboard":
            return arena.board(), False
        if (tool in ("read_entry", "rule")) != (me == REVIEWER):
            return "That tool isn't yours to use.", True
        if tool == "read_entry":
            return arena.read_entry(int(given.get("entry") or 0))
        if tool == "rule":
            if not isinstance(given.get("accept"), bool):
                return "accept must be true or false.", True
            with arena.lock:
                return arena.rule(int(given.get("entry") or 0), given["accept"], given.get("reason") or "")
        with arena.lock:
            return arena.submit(me, given.get("folder"), given.get("note"))

    def alive():  # a word every second: the run mustn't end because everyone is idle before the result is in
        while not arena.result:
            out({"method": "swarm/alive"})
            time.sleep(1)

    arena.save()
    threading.Thread(target=alive, daemon=True).start()
    serve("arena", TOOLS + REVIEW_TOOLS * arena.reviewed, call)


if __name__ == "__main__":
    main()
