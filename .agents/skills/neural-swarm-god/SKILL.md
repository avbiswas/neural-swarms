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
5. **Show the user** a short table (id, role in a few words, starts at t=0?,
   may message, budget), the swarm's total budget, and the shape you picked
   (lead and workers / pipeline / peers). Ask if they want changes.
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

policies:                          # optional: named permissions (see "Who talks to whom")
  lead:   {send: ["*"], write: [story]}
  writer: {send: [], write: [story]}

swarm:
  shared: [story]                  # optional: folders every agent can read
  start: [editor]                  # optional: who starts at t=0 (default: everyone)
  budget_tokens: 300000            # optional: the whole swarm's limit (default: agents' budgets added up)

agents:
  - id: editor                     # lowercase letters, digits, dashes; unique
    command: [neuralcode, --acp]   # how to start the agent (an ACP agent over stdio)
    model: <exact id from the user>
    budget_tokens: 200000          # this agent's own limit, across all its turns
    policies: [lead]               # only if the file has policies; then every agent lists its own ([] is fine)
    prompt: |                      # OR prompt_file: prompts/editor.md (relative to the yaml)
      You are the editor on a team of agents working on ...
```

## Where agents work

Agents don't work in this repo. Each one gets its own empty folder inside the
run, which it can write and every teammate can read. There is no git, no branch
and no project to "integrate into", so don't say so in prompts.
- When agents build **one thing together** (a library and its tests, a story,
  a report), put it in a shared folder (`swarm.shared: [lib]`) and say in each
  prompt which files it owns there ("write `lib/durations.py`"). With policies,
  give `write` on that folder to the agents that produce it.
- Drafts, notes and scratch work stay in an agent's own folder.

## Who starts, and who talks to whom

**`swarm.start`** lists the agents that get their prompt at t=0. Everyone else
sleeps (no process, no cost) until the first message reaches them, and then
starts with its prompt plus that message. Leave it out and everyone starts at
once. Use it when one agent should hand out the work: start only that one.

**`policies`** are named sets of permissions, attached to agents by name:
- `send`: who it may *start* a conversation with (agent ids, or `"*"` for everyone).
- `write`: which shared folders it may write. Everyone can read every shared
  folder and every teammate's folder; an agent always writes its own folder.
- Anyone may answer a message sent to it, once per message, even with
  `send: []`. So a worker that only answers its lead needs no send rights.
- No `policies:` at all means everyone may message everyone and write every
  shared folder. Once the file has policies, every agent lists its own.

Pick a shape for the problem, and say which one when you show the user:
- **Lead and workers** (most tasks): `start: [lead]`; the lead has `send: ["*"]`,
  workers have `send: []` and answer when asked. The lead's prompt says whom
  to ask for what, and that it waits by ending its turn.
- **Pipeline**: each agent may send only to the next (`send: [next-id]`), so
  work flows one way; start the first.
- **Peers**: no policies; everyone starts and talks to anyone. Good for small
  teams that need lots of back-and-forth; noisier and costlier.
- **Lead that hires**: when how many workers are needed depends on the work
  (one per city, per file, per source), list one agent and describe the worker
  as a *template*; the lead creates them while it runs. See "Templates".

## Templates: agents created while the swarm runs

```yaml
policies:
  editor:
    write: [guide]
    spawn: {templates: [writer], max: 4, depth: 1}   # up to 4 agents; they can't create more
  writer: {write: [guide]}
templates:                         # same fields as an agent; not started at launch
  - id: writer
    command: [neuralcode, --acp]
    model: <exact id from the user>
    budget_tokens: 60000           # taken out of its creator's budget when created
    policies: [writer]
    prompt: |
      You write one section of ..., for the editor who created you. ...
```

- An agent with a `spawn` grant gets a `spawn_agent(template, name, task)` tool.
  The new agent starts with the template's prompt plus the task, which arrives
  as a request from its creator; its reply wakes the creator.
- A created agent never gets more than its creator: its policies are cut down
  to the creator's, its budget comes out of the creator's, and `depth` limits
  how many generations deep it goes. If the creator stops, so do its agents.
- A creator and the agents it creates can always message each other, so a
  template's policies usually need no `send` at all.
- Give the creator enough budget for itself *plus* every agent it may create
  (`max` × the template's budget). The validator checks the rights and budget.
- The template's prompt can't know the task; write it as a role ("you write one
  city section ... in the format the editor asks for"), and put the specifics in
  the lead's prompt ("create one writer per city, give each its city and format").

The validator rejects a swarm where someone could never be reached from the
starters, so check that every sleeping agent is someone's `send` target.

## Writing agent prompts

Each agent starts knowing only its prompt. Say in it:
- who it is and what it is responsible for, and what it is NOT responsible for
- the swarm's overall goal, and who the other agents are (by id and role)
- whom it reports to or asks, and what it should send them ("reply with the
  culprit and the file name"), and what "done" means for its part

The harness adds the rest to the end of every prompt: the agent's own folder,
its teammates' folders, the shared folders and which it may write, who started
at t=0, whom it may message, and its budget. So name a shared folder in a prompt
("write the outline to the shared `story` folder") and leave the paths out.

Every agent has a `send_message` tool, and the harness tells it how to use it:
to wait for a teammate it ends its turn and is woken when a message arrives.
So a prompt says who to tell or ask, never "check the folder until it appears".
A request (`expect_reply`) always gets an answer back: a reply, a note that
the other agent ended its turn without replying, or that it failed.

## Budgets

Two limits, both counted in tokens (prompts included), across every turn:
- **Each agent's `budget_tokens`.** A short writing task is 50k-200k per agent;
  an agent that writes or tests code needs 200k-500k, a coding lead 150k-300k.
  Don't shrink budgets to look cheap: an agent that runs out mid-task wastes
  everything it spent. At 80% the agent is told to wrap up; at 100% it is
  stopped and anyone waiting on it is told it failed.
- **The whole swarm's `swarm.budget_tokens`** (optional). When it runs out,
  everyone stops and the run ends. Set it below the agents' budgets added up
  when you want them to share a pool (no agent's own budget can be bigger than
  it). Leave it out when the agents' budgets already add up to what the user
  wants to spend.
- The harness caps are 8 agents and 2,000,000 tokens for the whole swarm. The
  validator rejects a file over them; don't work around a cap, tell the user.
- In step 5, show each agent's budget and the swarm's total.

The schema lives in `config.py` if you need the details.
