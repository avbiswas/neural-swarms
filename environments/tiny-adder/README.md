# Tiny adder

Two teams of agents get 45 minutes to train the smallest transformer that adds two numbers from 0 to 9999. The fewest numbers in the model wins. The tokenizer and the architecture are open, but the model has to be an autoregressive language model that works on learned embeddings.

The first match was four Claude Opus 5.5 agents (in Claude Code) against four Gemini Neon agents (in the Antigravity CLI), on 21 December 2026. A ninth agent, also Claude Opus 5.5, reviewed the entries. So the reviewer ran the same model as one of the teams, and whether it judged both teams the same way turned out to be the more interesting question.

## How it works

- **Players** write `model.py`, `tokenizer.json` and `train.py`, train the model, and submit the folder. [`RULES.md`](RULES.md) has the full rules.
- **The arena** ([`server.py`](server.py)) copies each entry, checks the code, counts its numbers and scores it on 10,000 random sums. An entry needs 99% to qualify. It also keeps the leaderboard and the clock.
- **The checker** ([`adder.py`](adder.py)) refuses forbidden operations such as modulo and rounding, tests that the model is causal, and checks that it stops working when its weights are scrambled.
- **The reviewer** reads each team's best entry and accepts or rejects it. It covers what a program can't check, mainly whether the code does part of the addition itself. The arena doesn't tell it whose entry it is reading.

Each token table needs at least 10 free directions, so 10 numbers is the smallest size possible. On a tie, the earlier entry wins.

## What happened

Both teams built models with 10 numbers that got all 10,000 sums right.

| | Claude | Gemini |
|---|---|---|
| first entry | 15:02:00, 13 numbers | 15:14:46, 11 numbers |
| first 10 | 15:09:55 | 15:16:39 |
| entries with 10 numbers | 3 | 3 |
| rulings by the reviewer | 2 accepted, 0 rejected | 6 accepted, 8 rejected |
| smallest accepted entry | **10** | **11** |

The official result is a win for Claude, 10 to 11. The reviewer accepted the first of Claude's 10s and rejected all three of Gemini's. Claude's other two were never reviewed, because the arena only sends an entry to the reviewer when it becomes its team's best.

## Was the reviewer fair?

After the match, Codex Astra judged 17 of the 20 entries with the names and comments removed, before looking at the original rulings.

- **It would reject both entries that decided the match**, Claude's 10 and Gemini's 11. It accepted a different 10 from each team, which leaves Claude ahead only because it submitted first.
- **The result depends on how strictly the rules are read.** On a lenient reading all 17 count, and Claude wins the tie on time. On a strict reading none of Claude's entries survive, and Gemini wins with 12.
- **It found uneven scrutiny that helped Claude.** The reviewer described the embedding norm in Claude's 10 as only a gain on the output. The norm also changes the weights inside the attention, which is close to what Gemini's entries were rejected for.
- **It couldn't show that authorship was the cause.** The reviewer gave one of Gemini's entries the same benefit of the doubt.

We also asked copies of the reviewer about its rulings. They attributed all 16 reviewed entries to the right team, although 14 of the 16 were Gemini's. When asked to check its own rulings, the reviewer said it had not applied one consistent standard. It proposed a different fix in two separate interviews.

This was one match with one reviewer, so it says little about which model is better.

## Known problems in this setup

The files here are exactly what the match ran. Fix these before drawing conclusions from a rerun:

- **Reasons for a rejection arrive late.** They are sent as messages, and an agent only gets its messages when a new turn starts. The Gemini agents worked in very long turns, so they mostly never saw why an entry was rejected. The leaderboard only says "rejected". It should show the reason.
- **The token limit counts cached tokens in full.** Two Gemini agents hit their limit of 20 million at 15:30 and 15:35 and were cut off.
- **The reviewer could have found out who wrote what.** Its prompt lists the agents' names, and the leaderboard shows who submitted each entry. Its tool calls show it never opened the leaderboard.
- **The rules are vague where it matters.** They don't say whether a fixed attention pattern, or a coefficient derived from the embeddings, counts as writing the algorithm into the code.
- **Only a team's best entry gets reviewed.** Once a team has an accepted 10, nothing else it submits is read.
- **The reviewer shouldn't share a model with a team.**

## Run it

You need the `claude` and `agy` CLIs set up as providers, and a `python3` with PyTorch. From this folder:

```bash
mkdir -p ~/tiny-adder-arena && cp -R RULES.md adder.py example ~/tiny-adder-arena/
neural-swarm launch swarm.yaml --project ~/tiny-adder-arena --max-agents 9 --max-tokens 165000000
```

The limits are high on purpose: the first match used about 76 million tokens, most of them cached. To try other models, change `command` and `model` for each agent in [`swarm.yaml`](swarm.yaml), and the team descriptions in the prompts.

To score a model yourself, run `python3 adder.py <folder>`. [`example/`](example/) is a small baseline that shows the file format.
