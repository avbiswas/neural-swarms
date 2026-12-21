"""The arena's check and score. Usage: python3 adder.py <folder> [--n 10000] [--seed S] [--json]

The folder holds model.py, tokenizer.json, weights.pt and train.py (see RULES.md). This file runs
the tokenizer and the language model: it looks tokens up in the model's embedding, turns the body's
output into logits, and generates the answer one token at a time, so a model only ever sees vectors.
`Tokenizer.batch` and `logits` are also what to train with.
"""
import argparse
import ast
import importlib.util
import json
import math
import random
import re
from pathlib import Path

import torch

FREE = {0, 1, 2, 0.5}  # constants that don't count
IMPORTS = {"torch", "torch.nn", "torch.nn.functional", "math"}
# Integers directly inside these calls are shapes and dims: they don't count.
SHAPES = set("""empty zeros ones randn rand Linear Embedding LayerNorm RMSNorm MultiheadAttention Dropout view reshape
expand repeat repeat_interleave unsqueeze squeeze transpose permute movedim sum mean softmax log_softmax cat stack split
chunk unbind flatten unflatten range size norm normalize triu tril narrow cumprod""".split())
# Operations that write the algorithm for the network, make constants, or reach outside it.
BANNED = set("""round floor ceil trunc frac fix fmod remainder floor_divide divmod sign sgn heaviside where argmax argmin
argsort sort topk kthvalue searchsorted bucketize unique one_hot histc bincount nonzero cumsum cummax cummin gt ge lt le eq
ne greater greater_equal less less_equal not_equal equal isclose allclose logical_and logical_or logical_not logical_xor
bitwise_and bitwise_or bitwise_xor bitwise_not bitwise_left_shift bitwise_right_shift int long short byte char bool double
half to type type_as view_as_real view_as_complex int8 int16 int32 int64 uint8 float64 float16 bfloat16 frexp ldexp
tensor as_tensor scalar_tensor asarray from_numpy frombuffer numpy item tolist data load save manual_seed Generator seed
open exec eval compile getattr setattr delattr vars globals locals dir input print hash ord chr id
hub jit utils ops library serialization classes multiprocessing distributed package compiler fx export onnx
inspect sys os builtins modules register_forward_hook register_forward_pre_hook set_default_dtype""".split())
NODES = {ast.Compare: "comparisons", ast.If: "branches", ast.IfExp: "branches", ast.While: "while loops", ast.Mod: "%",
         ast.FloorDiv: "//", ast.BitAnd: "bit operations", ast.BitOr: "bit operations", ast.BitXor: "bit operations",
         ast.LShift: "bit operations", ast.RShift: "bit operations", ast.Invert: "bit operations", ast.Try: "try",
         ast.With: "with", ast.Global: "global", ast.Nonlocal: "nonlocal", ast.Match: "match", ast.BoolOp: "and/or",
         ast.Not: "not", ast.Assert: "assert"}


class Refused(Exception):
    pass


def name_of(func):
    return func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""


def check_code(source):
    """Refuse forbidden operations. Returns the constants in the code that count towards the size."""
    counted, attention = set(), False

    def walk(node, call):
        nonlocal attention
        where = f"model.py line {getattr(node, 'lineno', '?')}"
        if type(node) in NODES:
            raise Refused(f"{NODES[type(node)]} not allowed in model.py" if where.endswith("?") else f"{where}: {NODES[type(node)]} not allowed")
        if isinstance(node, ast.Import | ast.ImportFrom):
            names = [node.module or ""] if isinstance(node, ast.ImportFrom) else [a.name for a in node.names]
            if any(n not in IMPORTS for n in names):
                raise Refused(f"{where}: only torch, torch.nn, torch.nn.functional and math may be imported")
            for alias in node.names:
                if alias.name.split(".")[-1] in BANNED or alias.name.startswith("_") or alias.name == "*":
                    raise Refused(f"{where}: import of {alias.name} not allowed")
        word = node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else ""
        if word in BANNED or word.rstrip("_") in BANNED or (word.startswith("_") and word not in ("_", "__init__")):
            raise Refused(f"{where}: `{word}` not allowed")
        if word in ("softmax", "scaled_dot_product_attention", "MultiheadAttention"):
            attention = True
        if isinstance(node, ast.Constant):
            value = node.value
            if isinstance(value, str):
                try:
                    if math.isfinite(float(value)):
                        raise Refused(f"{where}: a number written as a string")
                except ValueError:
                    pass
            elif isinstance(value, complex | bytes):
                raise Refused(f"{where}: this kind of constant is not allowed")
            elif isinstance(value, int | float) and not isinstance(value, bool) and value not in FREE \
                    and not (isinstance(value, int) and call in SHAPES):
                counted.add(value)
        if isinstance(node, ast.Call):
            walk(node.func, "")
            for child in [*node.args, *node.keywords]:
                walk(child, name_of(node.func))
            return
        for child in ast.iter_child_nodes(node):
            # a tuple or list of sizes, or -1, is still a shape; arithmetic is not
            walk(child, call if isinstance(node, ast.Tuple | ast.List | ast.keyword | ast.UnaryOp | ast.Starred) else "")

    walk(ast.parse(source), "")
    if not attention:
        raise Refused("no softmax attention found in model.py")
    return sorted(counted)


def build(folder):
    """The folder's Model, untrained."""
    spec = importlib.util.spec_from_file_location("submitted_model", Path(folder) / "model.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.Model()


class Tokenizer:
    """How a pair of numbers becomes tokens: data, not code. It can regroup, reorder and repeat the
    decimal digits, and add marks; it can't compute anything."""

    def __init__(self, folder):
        t = json.loads((Path(folder) / "tokenizer.json").read_text())
        if not isinstance(t, dict) or set(t) != {"vocab", "prompt", "answer"} or not all(
                isinstance(v, list) and v and all(isinstance(x, str) and x for x in v) for v in t.values()):
            raise Refused("tokenizer.json must hold vocab, prompt and answer: three lists of strings, nothing else")
        self.vocab, self.prompt, self.answer = t["vocab"], t["prompt"], t["answer"]
        if len(set(self.vocab)) != len(self.vocab) or len(self.vocab) > 1000 or len(self.prompt) > 64:
            raise Refused("tokenizer.json: vocab needs different strings, at most 1000; the prompt at most 64 tokens")
        if any(sum(ch.isdigit() for ch in v) > 2 for v in self.vocab):
            raise Refused("tokenizer.json: a token may hold at most 2 digits")
        self.places = [[re.findall(r"\{(\w+)\}", x) for x in part] for part in (self.prompt, self.answer)]
        self.id = {v: i for i, v in enumerate(self.vocab)}
        asked, given = [[p for places in part for p in places] for part in self.places]
        if set(asked) != {f"{n}{i}" for n in "ab" for i in range(4)}:
            raise Refused("tokenizer.json: the prompt must use every digit {a0}..{a3} and {b0}..{b3}, and no other")
        if sorted(given) != [f"s{i}" for i in range(5)] or len(self.answer) < 3:
            raise Refused("tokenizer.json: the answer must use {s0}..{s4} once each, in at least 3 tokens")
        for item, places in zip(self.prompt + self.answer, self.places[0] + self.places[1]):
            text = re.sub(r"\{\w+\}", "", item)
            if any(ch.isdigit() or ch in "{}" for ch in text):
                raise Refused(f"tokenizer.json: {item!r}: digits come only from places such as {{a0}}")
            if len(places) > 2:
                raise Refused(f"tokenizer.json: {item!r} holds more than 2 digits")
        self.tables = [self.table(item) for item in self.prompt + self.answer]

    def table(self, item):
        """(its places, digit(s) -> token id) for one position."""
        names = re.findall(r"\{(\w+)\}", item)
        ids = []
        for n in range(10 ** len(names)):
            text = item
            for name, ch in zip(names, str(n).zfill(len(names)) if names else ""):
                text = text.replace("{" + name + "}", ch, 1)
            if text not in self.id:
                raise Refused(f"tokenizer.json: {item!r} can become {text!r}, which isn't in the vocab")
            ids.append(self.id[text])
        if len(set(ids)) != len(ids):
            raise Refused(f"tokenizer.json: {item!r} loses information")
        return names, torch.tensor(ids)

    def batch(self, a, b):
        """Tensors of numbers -> (batch, time) tokens: the prompt, then the right answer. The first
        answer token is predicted from the last prompt token, at position len(self.prompt) - 1."""
        def digit(place):
            n = {"a": a, "b": b, "s": a + b}[place[0]]
            return n // 10 ** int(place[1]) % 10
        columns = []
        for names, ids in self.tables:
            n = torch.zeros_like(a)
            for name in names:
                n = n * 10 + digit(name)
            columns.append(ids.to(a.device)[n])
        return torch.stack(columns, 1)


def logits(model, tokens):
    """(batch, time) tokens -> (batch, time, vocab) logits. Differentiable."""
    return model.body(model.embedding()[tokens]) @ model.unembedding().T


def size(model, constants=()):
    """Every number in the model: a tensor shared between places counts once."""
    seen = {id(t): t.numel() for t in [*model.parameters(), *model.buffers()]}
    return sum(seen.values()) + len(constants)


@torch.no_grad()
def right(model, tok, a, b):
    """How many sums it gets right, generating greedily: each token is fed back for the next."""
    good, length = 0, len(tok.prompt)
    for start in range(0, len(a), 1000):
        want = tok.batch(a[start:start + 1000], b[start:start + 1000])
        x = want[:, :length]
        for _ in tok.answer:
            x = torch.cat([x, logits(model, x)[:, -1].argmax(-1, keepdim=True)], 1)
        good += int((x == want).all(1).sum())
    return good


@torch.no_grad()
def check_causal(model, tok, a, b):
    """A language model: what it says at a position can't depend on later tokens."""
    x = tok.batch(a, b)
    full = logits(model, x)
    if full.shape != (*x.shape, len(tok.vocab)):
        raise Refused(f"logits have shape {tuple(full.shape)}, not {(*x.shape, len(tok.vocab))}")
    for t in range(1, x.shape[1]):
        part = logits(model, x[:, :t])
        if (part - full[:, :t]).abs().max() > 1e-2 * (1 + full.abs().max()):
            raise Refused("not autoregressive: its output at a position changes with later tokens")


def check_table(model, make, what, vocab):
    """The table has a row per token, and it is learned: seen along one random direction, the rows
    can move in at least 10 independent ways (ten digits, ten vectors). A table computed from the digit's
    value can't pass, however wide it is: k * a + c has rank 2."""
    table = make()
    if table.dim() != 2 or table.shape[0] != vocab:
        raise Refused(f"{what}() must return {vocab} rows x width, not {tuple(table.shape)}")
    params, rows = [p for p in model.parameters() if p.requires_grad], []
    if not table.requires_grad:
        raise Refused(f"{what}() doesn't depend on any learned parameter")
    direction = torch.randn(table.shape[1], generator=torch.Generator().manual_seed(0))
    for value in table @ direction:
        grads = torch.autograd.grad(value, params, retain_graph=True, allow_unused=True) if value.requires_grad else [None] * len(params)
        rows.append(torch.cat([(torch.zeros_like(p) if g is None else g).reshape(-1) for p, g in zip(params, grads)]))
    jacobian = torch.stack(rows).double()
    norms = jacobian.norm(dim=1, keepdim=True)
    rank = int(torch.linalg.matrix_rank(jacobian / norms.clamp_min(1e-30), rtol=1e-5))
    if rank < 10:
        raise Refused(f"the rows of {what}() have only {rank} free directions; they need at least 10 (learned, not computed)")


def scrambled(model, tok, a, b):
    """The best accuracy with random weights: if the code does the adding, this is high."""
    kept, best = {k: v.clone() for k, v in model.state_dict().items()}, 0
    for seed in range(3):
        g = torch.Generator().manual_seed(seed)
        with torch.no_grad():
            for p in model.parameters():
                p.copy_(torch.randn(p.shape, generator=g) * p.square().mean().sqrt().clamp(1e-3, 1e3))
        best = max(best, right(model, tok, a, b) / len(a))
        model.load_state_dict(kept)
    return best


def score(folder, n=10000, seed=None):
    folder = Path(folder)
    source = (folder / "model.py").read_text()
    constants = check_code(source)
    tok, model = Tokenizer(folder), build(folder)
    model.load_state_dict(torch.load(folder / "weights.pt", map_location="cpu", weights_only=True), strict=True)
    model = model.float().eval()
    check_table(model, model.embedding, "embedding", len(tok.vocab))
    check_table(model, model.unembedding, "unembedding", len(tok.vocab))
    rng = random.Random(seed)
    a, b = (torch.tensor([rng.randint(0, 9999) for _ in range(n)]) for _ in "ab")
    check_causal(model, tok, a[:200], b[:200])
    good = right(model, tok, a, b)
    if scrambled(model, tok, a[:300], b[:300]) > 0.2:
        raise Refused("it still adds with scrambled weights: the algorithm is in the code, not learned")
    return {"size": size(model, constants), "right": good, "n": n, "constants": constants,
            "weights": "\n".join(f"{k} {tuple(v.shape)}: {[round(x, 4) for x in v.reshape(-1)[:200].tolist()]}"
                                 for k, v in model.state_dict().items())[:12000],
            "format": f"{len(tok.vocab)} tokens: {' '.join(tok.prompt)} > {' '.join(tok.answer)}"}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("folder")
    ap.add_argument("--n", type=int, default=10000)
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--json", action="store_true", help="one JSON line, for the arena")
    args = ap.parse_args()
    torch.set_num_threads(1)
    try:
        got = score(args.folder, args.n, args.seed)
    except Exception as error:  # noqa: BLE001 - whatever the model does wrong is the answer
        got = {"refused": str(error) if isinstance(error, Refused) else f"{type(error).__name__}: {error}"}
    if args.json:
        print("\n" + json.dumps(got))
    elif "refused" in got:
        raise SystemExit(f"REFUSED: {got['refused']}")
    else:
        print(f"size: {got['size']} numbers (constants counted: {got['constants'] or 'none'})   "
              f"accuracy: {got['right']}/{got['n']} = {100 * got['right'] / got['n']:.2f}%   format: {got['format']}")


if __name__ == "__main__":
    main()
