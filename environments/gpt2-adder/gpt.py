"""The one architecture allowed: a GPT-2 style decoder-only transformer (as in nanoGPT).

Token + learned position embeddings, n_layer blocks of [LayerNorm, causal multi-head
self-attention, LayerNorm, MLP with GELU] with residual connections, a final LayerNorm,
and a linear head to the 14 tokens. You choose the numbers in the config; nothing else.
"""
import json
import math
from dataclasses import dataclass

import torch
from torch import nn
from torch.nn import functional as F

VOCAB = 14        # 0-9 digits, 10 '+', 11 '=', 12 '$' (end), 13 '_' (padding, if you want it)
BLOCK_SIZE = 16   # longest sequence the referee feeds: a 10-token prompt plus 6 generated tokens


@dataclass
class Config:
    n_layer: int = 2
    n_head: int = 2
    n_embd: int = 32
    n_mlp: int = 128      # hidden size of each MLP (GPT-2 uses 4 * n_embd)
    bias: bool = True     # biases in the Linear layers and LayerNorms
    tie: bool = True      # share the token embedding with the output head (GPT-2 does)
    PAD: bool = False     # see eval.py
    REVERSE: bool = False

    @classmethod
    def load(cls, path):
        return cls(**json.loads(open(path).read()))


class SelfAttention(nn.Module):
    def __init__(self, c):
        super().__init__()
        assert c.n_embd % c.n_head == 0
        self.n_head = c.n_head
        self.c_attn = nn.Linear(c.n_embd, 3 * c.n_embd, bias=c.bias)
        self.c_proj = nn.Linear(c.n_embd, c.n_embd, bias=c.bias)

    def forward(self, x):
        B, T, C = x.shape
        q, k, v = self.c_attn(x).split(C, dim=2)
        q, k, v = (t.view(B, T, self.n_head, C // self.n_head).transpose(1, 2) for t in (q, k, v))
        y = F.scaled_dot_product_attention(q, k, v, is_causal=True)
        return self.c_proj(y.transpose(1, 2).contiguous().view(B, T, C))


class MLP(nn.Module):
    def __init__(self, c):
        super().__init__()
        self.c_fc = nn.Linear(c.n_embd, c.n_mlp, bias=c.bias)
        self.c_proj = nn.Linear(c.n_mlp, c.n_embd, bias=c.bias)

    def forward(self, x):
        return self.c_proj(F.gelu(self.c_fc(x)))


class Block(nn.Module):
    def __init__(self, c):
        super().__init__()
        self.ln_1 = nn.LayerNorm(c.n_embd, bias=c.bias)
        self.attn = SelfAttention(c)
        self.ln_2 = nn.LayerNorm(c.n_embd, bias=c.bias)
        self.mlp = MLP(c)

    def forward(self, x):
        x = x + self.attn(self.ln_1(x))
        return x + self.mlp(self.ln_2(x))


class GPT(nn.Module):
    def __init__(self, c):
        super().__init__()
        self.config = c
        self.wte = nn.Embedding(VOCAB, c.n_embd)
        self.wpe = nn.Embedding(BLOCK_SIZE, c.n_embd)
        self.h = nn.ModuleList(Block(c) for _ in range(c.n_layer))
        self.ln_f = nn.LayerNorm(c.n_embd, bias=c.bias)
        self.lm_head = nn.Linear(c.n_embd, VOCAB, bias=False)
        if c.tie:
            self.lm_head.weight = self.wte.weight
        self.apply(self._init)
        for name, p in self.named_parameters():
            if name.endswith("c_proj.weight"):
                nn.init.normal_(p, mean=0.0, std=0.02 / math.sqrt(2 * c.n_layer))

    def _init(self, m):
        if isinstance(m, nn.Linear):
            nn.init.normal_(m.weight, mean=0.0, std=0.02)
            if m.bias is not None:
                nn.init.zeros_(m.bias)
        elif isinstance(m, nn.Embedding):
            nn.init.normal_(m.weight, mean=0.0, std=0.02)

    def forward(self, idx):
        T = idx.shape[1]
        x = self.wte(idx) + self.wpe(torch.arange(T, device=idx.device))
        for block in self.h:
            x = block(x)
        return self.lm_head(self.ln_f(x))

    def size(self):
        """Every distinct number in the model (a tied weight counts once)."""
        return sum(p.numel() for p in self.parameters()) + sum(b.numel() for b in self.buffers())
