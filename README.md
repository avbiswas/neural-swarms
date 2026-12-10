# neural-swarms

A minimal harness that gives birth to swarms of coding agents.

## The God agent

The God agent is a skill, not a program: `.agents/skills/god/` (also linked as `.claude/skills/god`), so any coding agent that reads skills can play God: neural-code, Claude Code, others. Describe a problem and it writes `control/swarm.yaml`:

```yaml
name: night-train-mystery
goal: "Co-write a short murder mystery set on a night train"
agents:
  - id: planner
    command: [neuralcode, --acp]      # how to start the agent
    model: deepseek/deepseek-v4-flash
    budget_tokens: 150000
    prompt_file: prompts/planner.md   # or prompt: "..."
  - id: writer
    ...
swarm: {}                             # how agents connect: coming later
```

Check a swarm file (the God agent runs this too, until it says OK):

```bash
uv run validate.py control/swarm.yaml --max-agents 8 --max-tokens 2000000
```

## Running a swarm

Every swarm gets an ID, and you follow it by that ID.

```bash
uv run swarm.py up                          # terminal 1: the supervisor (starts swarms when asked)
uv run swarm.py launch control/swarm.yaml   # prints an ID like night-train-mystery-584c (the God agent runs this)
uv run swarm.py watch night-train-mystery-584c   # stream every agent, prefixed by its id
uv run swarm.py ls                          # every run and its state
uv run swarm.py stop <id>
```

`launch` only validates the file and drops a request in `control/requests/`. The supervisor, which you start outside any sandbox, starts the harness for it. That's because the God agent runs `launch` from inside its own sandbox, and anything it started directly would inherit that sandbox: no network, writes only in the repo.

The harness talks to every agent over ACP and writes everything that happens to `runs/<id>/events.db` (SQLite). It is the only writer; `watch` and the views to come only read it.

```
runs/<id>/
  swarm.json      what was launched, prompt files read in
  events.db       one row per event: text, tool calls, results, usage, permissions, start/done
  agents/<agent>/ each agent's working folder
  logs/           each agent's stderr; harness.log
```

From Python: `from swarm import launch; run_id = launch("control/swarm.yaml")`.
