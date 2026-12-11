"""The scorer. Usage: python eval.py <submission folder> [--n 10000] [--seed S] [--json]

A submission folder holds:
  config.json  the Config fields from gpt.py (n_layer, n_head, n_embd, n_mlp, bias, tie, PAD, REVERSE)
  weights.pt   the state_dict of gpt.GPT(Config), loaded with strict=True

Decoding is done here, greedily, one token at a time, on the CPU:
  prompt = digits of a, '+', digits of b, '='          (a and b from 0 to 9999)
  answer = up to 6 generated tokens, stopping at '$' or any non-digit
PAD=True     writes a and b with 4 digits each (0007+0042=) and expects a 5-digit answer (00049)
REVERSE=True expects the answer's digits least-significant first (49 -> 94, or 94000 with PAD)
It counts if the answer's digits, read back, equal a + b.
"""
import argparse
import json
import random
import sys
from pathlib import Path

import torch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gpt import GPT, Config  # noqa: E402

PLUS, EQ = 10, 11


def load(folder):
    c = Config.load(Path(folder) / "config.json")
    model = GPT(c)
    model.load_state_dict(torch.load(Path(folder) / "weights.pt", map_location="cpu", weights_only=True), strict=True)
    return model.eval(), c


def digits(n, width=None):
    return [int(ch) for ch in (str(n).zfill(width) if width else str(n))]


@torch.no_grad()
def score(model, c, pairs):
    w = 4 if c.PAD else None
    prompts = [digits(a, w) + [PLUS] + digits(b, w) + [EQ] for a, b in pairs]
    groups = {}
    for j, p in enumerate(prompts):  # without PAD prompts differ in length: decode each length as one batch
        groups.setdefault(len(p), []).append(j)
    right = 0
    for idx in groups.values():
        for start in range(0, len(idx), 1000):
            part = idx[start:start + 1000]
            x = torch.tensor([prompts[j] for j in part])
            for _ in range(6):
                x = torch.cat([x, model(x)[:, -1].argmax(-1, keepdim=True)], 1)
            for j, row in zip(part, x[:, len(prompts[part[0]]):].tolist()):
                ds = []
                for t in row:
                    if t > 9:
                        break
                    ds.append(t)
                if c.REVERSE:
                    ds = ds[::-1]
                a, b = pairs[j]
                right += bool(ds) and int("".join(map(str, ds))) == a + b
    return right


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("folder")
    ap.add_argument("--n", type=int, default=10000)
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--json", action="store_true", help="one JSON line, for the arena")
    args = ap.parse_args()
    torch.set_num_threads(2)
    model, c = load(args.folder)
    rng = random.Random(args.seed)
    pairs = [(rng.randint(0, 9999), rng.randint(0, 9999)) for _ in range(args.n)]
    right = score(model, c, pairs)
    if args.json:
        return print(json.dumps({"size": model.size(), "right": right, "n": args.n, "config": c.__dict__}))
    print(f"size: {model.size()} numbers   accuracy: {right}/{args.n} = {100 * right / args.n:.2f}%   "
          f"layers={c.n_layer} heads={c.n_head} embd={c.n_embd} mlp={c.n_mlp} bias={c.bias} tie={c.tie} PAD={c.PAD} REVERSE={c.REVERSE}")


if __name__ == "__main__":
    main()
