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
