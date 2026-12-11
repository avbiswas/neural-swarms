# neural-swarms


Any coding agent can read the `neural-swarm-god` skill and launch a swarm!

A minimal harness that gives birth to swarms of coding agents. Describe a problem, and the `neural-swarm-god` agent designs a team of agents for it; the harness runs them and records everything they do.

https://github.com/user-attachments/assets/490cd51a-0541-4cf4-a768-75bd01db72d4

> **Work in progress.** Being built step by step for a video on [Neural Breakdown with AVB](https://www.youtube.com/@avb_fj).

## What works so far

- **The `neural-swarm-god` skill** (`.agents/skills/neural-swarm-god/`): describe a problem, get a validated `swarm.yaml` with an agent per role, and launch it. Works with any coding agent that reads skills.
- **Any ACP agent can join a swarm.** The first one is [neural-code](https://github.com/avbiswas/neural-code), a minimal coding agent built in an earlier video.
- **Agents message each other** with one tool, `send_message`. To wait, an agent ends its turn; a message wakes it up again, in the same conversation. A run ends when nobody is working and no mail is left.
- **Who starts, and who may talk to whom, is set in the yaml.** `swarm.start` names the agents that begin; the rest sleep until their first message. Named `policies` say whom each agent may message and which shared folders it may write; anyone may answer a message sent to it.
- **Token budgets are enforced**, per agent and for the whole swarm, with estimated cost from public model prices.
- **Launch returns an ID.** The harness runs every agent and logs every event to SQLite (`runs/<id>/events.db`).
- **Live web view**: every run's agents, token budgets, transcripts and files as they're written, plus a timeline of tool calls, messages and who was asleep, with replay.

## Try it

```bash
uv run swarm.py up                          # supervisor + web view at http://localhost:8642
uv run swarm.py launch control/swarm.yaml   # prints the run's ID and a link to follow it
uv run swarm.py watch <id>                  # or follow it in the terminal
```

Open http://localhost:8642 while `swarm.py up` is running to see every run; `#/run/<id>` goes straight to one (keys `1`–`9` jump to an agent, `Esc` back to the overview).

`uv run validate.py control/swarm.yaml` checks a swarm file without launching it.
