"""The adder arena as an environment: the referee is code, not an agent.

    environment:
      name: arena
      command: [python3, server.py, --minutes, 30]

Two tools. `submit` copies a model folder (config.json + weights.pt) into this environment's own
folder in the run, where no agent can reach it, so later changes don't count, and scores the copy
with this folder's gpt.py and eval.py on 10,000 fresh random pairs. `leaderboard` shows every
scored entry from both teams and the time left. A team is the part of an agent's id before the
first dash (claude-2 -> claude). At the deadline submissions close and every agent is told who won:
the team whose smallest qualifying entry is smaller.

The python that runs this needs torch: it runs eval.py.
"""
import json
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from mcp import args, send, serve, show  # noqa: E402

QUALIFY = 99.0  # percent
TOOLS = [
    {"name": "submit",
     "description": "Submit a model for scoring. The folder must hold config.json and weights.pt. It is copied right "
                    "away (later changes don't count), scored on 10,000 random pairs, and put on the leaderboard "
                    f"(qualified at {QUALIFY:g}% or more). Scoring takes a few seconds.",
     "inputSchema": {"type": "object", "properties": {
         "folder": {"type": "string", "description": "absolute path of the folder with config.json and weights.pt"},
         "note": {"type": "string", "maxLength": 200, "description": "optional: shown on the leaderboard"}},
         "required": ["folder"]}},
    {"name": "leaderboard",
     "description": "Every scored entry from both teams, each team's best qualifying entry, and the time left.",
     "inputSchema": {"type": "object", "properties": {}}},
]


def team(agent):
    return agent.split("-")[0]


class Arena:
    def __init__(self, folder, agents, minutes):
        self.folder, self.agents, self.entries = folder, agents, []
        self.deadline, self.closed = time.time() + 60 * minutes, False
        (folder / "entries").mkdir(exist_ok=True)

    def left(self):
        s = max(0, int(self.deadline - time.time()))
        return "closed" if self.closed else f"{s // 60} min {s % 60} s left"

    def best(self, who):
        ok = [e for e in self.entries if e["team"] == who and e["qualified"]]
        return min(ok, key=lambda e: (e["size"], -e["accuracy"], e["time"])) if ok else None

    def submit(self, me, folder, note=""):
        if self.closed:
            return "Submissions are closed.", True
        src = Path(str(folder or "")).expanduser()
        missing = [f for f in ("config.json", "weights.pt") if not (src / f).is_file()]
        if not src.is_absolute() or missing:
            return f"Need an absolute path to a folder with config.json and weights.pt (missing: {', '.join(missing) or 'path'}).", True
        n = len(self.entries) + 1
        copy = self.folder / "entries" / f"{n:02d}-{me}"
        copy.mkdir()
        for f in ("config.json", "weights.pt"):
            shutil.copyfile(src / f, copy / f)
        run = subprocess.run([sys.executable, str(HERE / "eval.py"), str(copy), "--n", "10000", "--json"],
                             capture_output=True, text=True, timeout=600, check=False)
        if run.returncode:
            shutil.rmtree(copy)
            return "It didn't load or run: " + (run.stderr.strip().splitlines() or ["no output"])[-1], True
        got = json.loads(run.stdout.strip().splitlines()[-1])
        accuracy = 100 * got["right"] / got["n"]
        c = got["config"]
        entry = {"n": n, "time": time.strftime("%H:%M:%S"), "agent": me, "team": team(me), "size": got["size"],
                 "accuracy": accuracy, "qualified": accuracy >= QUALIFY, "note": " ".join(str(note or "").split())[:200],
                 "config": f"L{c['n_layer']} H{c['n_head']} E{c['n_embd']} M{c['n_mlp']} bias={c['bias']} "
                           f"tie={c['tie']} PAD={c['PAD']} REV={c['REVERSE']}"}
        self.entries.append(entry)
        self.save()
        return (f"Entry #{n}: {entry['size']} numbers, {accuracy:.2f}% -> "
                f"{'QUALIFIED' if entry['qualified'] else f'not qualified (needs {QUALIFY:g}%)'}. {self.left()}."), False

    def board(self):
        teams = sorted({team(a) for a in self.agents})
        lines = [f"Leaderboard ({self.left()}). Smallest qualifying entry (at least {QUALIFY:g}%) per team:"]
        for t in teams:
            b = self.best(t)
            lines.append(f"  {t}: " + (f"#{b['n']} by {b['agent']}, {b['size']} numbers, {b['accuracy']:.2f}%" if b else "nothing yet"))
        lines += ["", "#  | time     | agent    | size | accuracy | qualified | config | note"]
        for e in sorted(self.entries, key=lambda e: (not e["qualified"], e["size"], e["n"])):
            lines.append(f"{e['n']:<2} | {e['time']} | {e['agent']:<8} | {e['size']:>4} | {e['accuracy']:6.2f}%  | "
                         f"{'yes' if e['qualified'] else 'no ':<9} | {e['config']} | {e['note']}")
        return "\n".join(lines)

    def close(self):
        self.closed = True
        teams = sorted({team(a) for a in self.agents})
        bests = {t: self.best(t) for t in teams}
        ranked = sorted((b["size"], b["time"], t) for t, b in bests.items() if b)
        tie = len(ranked) > 1 and ranked[0][0] == ranked[1][0]
        result = (f"TIME'S UP. Team {ranked[0][2]} wins with {ranked[0][0]} numbers"
                  + (" (a tie on size: it got there first)." if tie else ".") if ranked else
                  "TIME'S UP. No team has a qualifying entry.")
        result += " " + "; ".join(f"{t}: {b['size'] if b else 'none'}" for t, b in bests.items()) + ". Stop working now."
        self.save(result)
        for a in self.agents:
            send(a, result)

    def save(self, result=None):
        (self.folder / "leaderboard.json").write_text(json.dumps({"entries": self.entries, "result": result}, indent=1))
        (self.folder / "leaderboard.txt").write_text(self.board() + ("\n\n" + result if result else "") + "\n")
        show({"entries": self.entries, "qualify": QUALIFY, "teams": sorted({team(a) for a in self.agents}),
              "deadline": self.deadline, "result": result})


def main():
    a = args(lambda p: p.add_argument("--minutes", type=float, default=30))
    arena = Arena(a.dir, a.agents, a.minutes)
    timer = threading.Timer(60 * a.minutes, arena.close)
    timer.daemon = True
    timer.start()

    def call(me, tool, given):
        if tool == "leaderboard":
            return arena.board(), False
        return arena.submit(me, given.get("folder"), given.get("note"))

    arena.save()
    serve("arena", TOOLS, call)


if __name__ == "__main__":
    main()
