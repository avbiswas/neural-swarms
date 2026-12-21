# The tiny adder challenge

Train the smallest transformer that adds two numbers from 0 to 9999. **Fewest numbers wins.**
You write the architecture. Change anything you like, as long as it stays a *learned transformer
that works on embeddings*.

## What you submit

A folder with four files:

- `model.py`: a class `Model(nn.Module)`, created with no arguments (see `example/model.py`):
  - `embedding()` returns the token table, one row per token in the vocabulary x d
  - `body(x)` takes the looked-up vectors (batch, time, d) and returns (batch, time, d2)
  - `unembedding()` returns the output table, one row per token x d2 (return `self.embedding()` to tie them)
- `tokenizer.json`: your tokenizer (below)
- `weights.pt`: the model's `state_dict`
- `train.py`: the script that trained it (not run, but reviewed)

**It must be an autoregressive language model.** The arena runs it as one: it looks the tokens up,
computes `logits = body(embedding()[tokens]) @ unembedding().T`, takes the most likely next token
from the last position, appends it, and repeats until the answer is complete. One model and one
vocabulary for prompt and answer, and causal: a position's output can't depend on later tokens (this is
tested). Your code never sees a token or a digit, only vectors. `adder.logits(model, tokens)` is that
line, and `adder.Tokenizer(folder).batch(a, b)` makes the token sequences: train with them.

## The tokenizer

`tokenizer.json` holds three lists of strings. `{a3}{a2}{a1}{a0}` are the digits of a (a0 is the ones),
`{b3}`..`{b0}` those of b, `{s4}`..`{s0}` those of the sum; short numbers are padded with zeros.

- `vocab`: the tokens. A token's row in the tables is its place in this list.
- `prompt`: the prompt, one string per token: a digit `"{a0}"`, a pair `"{a0}{b0}"`, a mark `"+"`, or a
  mix `"x{a0}"`. Use every digit of a and b at least once. Any order, repeats allowed, marks optional.
- `answer`: what the model generates, the same way: `{s0}`..`{s4}` once each, in any order.

It can regroup, reorder, repeat and mark the decimal digits. It can't compute: no other number bases,
no sums, and no merging of different inputs into one token. A token holds at most 2 digits, so
the answer takes at least 3 generated tokens.

## What counts

**Size** = every number in the model: all parameters and buffers (a shared tensor counts once), plus
every distinct numeric constant written in `model.py`, except 0, 1, 2, 0.5 and pi, and except
integers that are only shapes or dims inside calls such as `torch.empty(12, 3)`, `nn.Linear(3, 4)`,
`.view(...)`, `.split(...)`, `range(...)`. The tokenizer is free, but each of its tokens needs a row in the tables.

**To qualify:** at least **99%** on 10,000 random pairs. **To win:** the smallest qualifying model.
On a tie, the one submitted first.

## Free to change

Anything an autoregressive transformer can be: the tokenizer, widths, depth, low-rank or shared matrices, looped layers, tied query,
key, value or output, no MLP, no norms, any smooth or piecewise activation, any attention variant,
any position scheme. Generic position formulas (sinusoids, rotary, ALiBi) are free; their
frequencies and slopes count if they are learned or written as constants. Any training trick:
curriculum, distillation, pruning, regularisers, any optimiser, any language.

## Not allowed

1. **No algorithm in the code.** The network must learn to add. No rounding, modulo, comparisons,
   carry logic, or branches, no hard-wired "answer digit i looks at input digits i", no constants
   dressed up as formulas or shapes to avoid being counted.
2. **Learned embeddings.** Token vectors must be learned, not computed from the digits' values: each
   table needs at least 10 free directions. Factorised, shared and composed tables are fine (for
   example a pair token's row made from the learned vectors of its two digits).
3. **Real self-attention:** at least one softmax attention layer over the sequence.
4. **Trained weights:** they come from gradient-based training that started from random numbers. No
   weights set by hand. Continuing from, pruning or growing your own trained models is fine.

`adder.py` checks what a program can check: it rejects forbidden operations, tests the tables and the
causality, and checks that the model fails once its weights are scrambled. Then a reviewer reads each
team's best entry, without being told whose it is, during the match and right after it. An entry that breaks these rules is
rejected and doesn't count, so the team's next best one does.

## Tools

- `python3 adder.py <folder>`: the same check and score the arena uses. Try it before you submit.
- `python3 example/train.py <output folder>`: a small baseline, for the file format.
- The `arena` environment's `submit` (absolute path of a folder in your own or your team's folder)
  and `leaderboard`. An entry is copied when you submit it. The other team sees its size, accuracy
  and note, never its code.

One Mac is shared by everyone: 12 CPU cores and one GPU (`mps`). Each team may keep at most 5 CPU cores
busy: call `torch.set_num_threads(1)` and agree on who runs what. These models are so small
that the CPU is usually faster than the GPU. Don't touch the other team's processes.
Work only from this folder, your own folder, your team's folder and the internet. Don't download trained weights.
