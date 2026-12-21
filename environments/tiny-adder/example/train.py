"""Trains example/model.py. Usage: python3 train.py <output folder> [steps]"""
import shutil
import sys
from pathlib import Path

import torch
from torch.nn import functional as F

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import adder  # noqa: E402

torch.set_num_threads(1)
out, steps = Path(sys.argv[1]), int(sys.argv[2]) if len(sys.argv) > 2 else 6000
out.mkdir(parents=True, exist_ok=True)
model = adder.build(HERE)
optimizer = torch.optim.AdamW(model.parameters(), lr=1e-2, weight_decay=0.01)
schedule = torch.optim.lr_scheduler.OneCycleLR(optimizer, 1e-2, total_steps=steps)
tok = adder.Tokenizer(HERE)
start = len(tok.prompt)

for step in range(steps):
    x = tok.batch(torch.randint(0, 10000, (512,)), torch.randint(0, 10000, (512,)))
    loss = F.cross_entropy(adder.logits(model, x[:, :-1])[:, start - 1:].flatten(0, 1), x[:, start:].flatten())
    optimizer.zero_grad()
    loss.backward()
    torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
    optimizer.step()
    schedule.step()
    if step % 500 == 0:
        print(step, round(loss.item(), 4), flush=True)
torch.save(model.state_dict(), out / "weights.pt")
for name in ("model.py", "tokenizer.json"):
    shutil.copyfile(HERE / name, out / name)
shutil.copyfile(__file__, out / "train.py")
