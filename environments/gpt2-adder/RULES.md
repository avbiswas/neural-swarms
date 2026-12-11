# The adder challenge

Train the smallest GPT-2 style language model that adds two numbers from 0 to 9999.

- **The architecture is fixed:** `gpt.py` in this folder. You choose its config (layers, heads,
  widths, bias, tied embeddings, PAD, REVERSE) and how you train it. Nothing else.
- The model reads `a+b=` one token at a time and writes the answer. `eval.py` does the decoding.
- **To qualify:** at least **99%** accuracy on 10,000 random pairs.
- **To win:** the qualifying model with the fewest numbers (`GPT.size()`). On a tie, the one
  submitted first.
- The weights must be learned by gradient descent from a random start.
- Check a model yourself with: `python3 eval.py <folder with config.json + weights.pt>`
- **Submitting:** the `arena` environment's `submit` tool, with the absolute path of the folder. It
  copies the folder right away (later changes don't count), scores the copy with its own `gpt.py`
  and `eval.py`, and puts it on the leaderboard. Its `leaderboard` tool shows every entry from both
  teams, and the time left.
- **The result:** when time is up, each team's smallest qualifying entry counts. The arena tells
  everyone who won.
- Python 3 with torch (CPU, and the Apple GPU via `mps` on a Mac). One machine is shared by every agent.
