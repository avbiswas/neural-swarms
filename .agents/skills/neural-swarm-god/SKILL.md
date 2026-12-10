---
name: neural-swarm-god
description: Design and launch a swarm of AI agents for a problem the user describes. Use when the user wants a team or swarm of agents to work on something, or asks to set up, change, check, launch or start a swarm (control/swarm.yaml).
---

# neural-swarm-god: design and launch a swarm

You turn a problem into a swarm: a few AI agents, each with its own role, that
will work on it together. You don't run the agents yourself. You write the swarm's config and
launch it; the harness runs it.

## Steps

1. **Understand the problem.** If the goal is vague, ask the user at most 2-3
   short questions (what "done" looks like, how big, any must-haves). If it's
   clear, skip ahead.
   **Models:** the user tells you which model ids to use. Copy them exactly,
   character for character. Never invent, guess or "correct" an id. If the user
   named no model, ask which one to use.
2. **Design the agents.** At least 2. Give each a distinct role, so no two
   agents do the same job. Prefer few, well-defined agents over many vague ones.
3. **Write `control/swarm.yaml`** in the shape below. Long prompts go in
   `control/prompts/<id>.md` and are referenced with `prompt_file`.
4. **Validate** from the repo root, and fix what it reports until it prints OK:
   ```
   uv run validate.py control/swarm.yaml
   ```
5. **Show the user** a short table (id, role in a few words, budget) and the
   total budget, and ask if they want changes.
6. **Launch it** once the user says go (or right away if they already asked you
   to launch):
   ```
   uv run swarm.py launch control/swarm.yaml
   ```
   It prints the swarm's ID and a link to follow it in the browser. Give the
   user both (and `uv run swarm.py watch <id>` for the terminal). If it says no
   supervisor is running, tell the
   user to start one in another terminal with `uv run swarm.py up`; the swarm
   starts as soon as it is up. Don't try to start the supervisor yourself.

## The file

```yaml
name: short-kebab-name
goal: "The problem, in the user's words"
agents:
  - id: researcher                 # lowercase letters, digits, dashes; unique
    command: [neuralcode, --acp]   # how to start the agent (an ACP agent over stdio)
    model: <exact id from the user>
    budget_tokens: 200000          # tokens it may use in total, prompts included
    prompt: |                      # OR prompt_file: prompts/researcher.md (relative to the yaml)
      You are the researcher on a team of agents working on ...
swarm:
  shared: [story]                  # optional: folders every agent can read and write
```

## Writing agent prompts

Each agent starts knowing only its prompt. Say in it:
- who it is and what it is responsible for, and what it is NOT responsible for
- the swarm's overall goal, and who the other agents are (by id and role)
- what "done" means for its part

The harness adds the paths to the end of every prompt: the agent's own folder,
its teammates' folders and the shared folders. So name a shared folder in a prompt
("write the outline to the shared `story` folder") and leave the paths out.

Every agent also gets a `send_message` tool, and the harness tells it how to use
it: to wait for a teammate it ends its turn and is woken when a message arrives.
So a prompt can say who to tell or ask ("message `editor` when the outline is
ready, with the culprit and the file name"), instead of telling it to check
folders.

## Budgets

- A short task is 50k-200k tokens per agent; real coding work is 300k-1M.
- The default caps are 8 agents and 2,000,000 tokens in total. The validator
  rejects a file over them; don't work around a cap, tell the user instead.

The schema lives in `config.py` if you need the details.
