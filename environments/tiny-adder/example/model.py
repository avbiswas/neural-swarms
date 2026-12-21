"""A baseline: one attention layer and a small MLP, tied token table, learned positions."""
import torch
from torch import nn
from torch.nn import functional as F


class Model(nn.Module):
    def __init__(self):
        super().__init__()
        self.tokens = nn.Parameter(torch.randn(12, 16))
        self.positions = nn.Parameter(torch.randn(16, 16))
        self.qkv = nn.Linear(16, 48, bias=False)
        self.out = nn.Linear(16, 16, bias=False)
        self.up = nn.Linear(16, 64)
        self.down = nn.Linear(64, 16)
        self.norm1, self.norm2, self.norm3 = nn.LayerNorm(16), nn.LayerNorm(16), nn.LayerNorm(16)

    def embedding(self):
        return self.tokens

    def unembedding(self):
        return self.tokens

    def body(self, x):
        x = x + self.positions[:x.shape[1]]
        q, k, v = (t.unflatten(-1, (4, 4)).transpose(1, 2) for t in self.qkv(self.norm1(x)).chunk(3, -1))
        x = x + self.out(F.scaled_dot_product_attention(q, k, v, is_causal=True).transpose(1, 2).flatten(2))
        return self.norm3(x + self.down(F.gelu(self.up(self.norm2(x)))))
