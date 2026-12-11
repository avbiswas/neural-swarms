"""A one-stock market in rounds, after Smith, Suchanek & Williams (1988).

Every trader starts with the same cash and shares. After each round every share pays a dividend
(a coin flip between two values), so a share is worth (average dividend) x (rounds left), falling
to nothing after the last round. Each round every trader places one order and they all clear at a
single price. The score is cash at the end.

Two games on top of that (see RULES): `bubble`, the classic experiment, and `bloodbath`, which
adds inside tips, short selling and an elimination after every round from round 2.
"""
import random
import secrets
from dataclasses import dataclass


@dataclass(frozen=True)
class Rules:
    rounds: int = 10
    dividends: tuple = (0, 20)
    cash: int = 1000
    shares: int = 10
    short: int = 0  # how far below 0 shares a trader may sell
    tips: int = 0  # traders told each round's dividend in advance, privately
    cuts: tuple = ()  # after these rounds the poorest trader is eliminated (the final is always a duel)

    def value(self, r):
        """What a share is worth on average before round r trades: the dividends still to come."""
        return sum(self.dividends) / len(self.dividends) * max(0, self.rounds - r + 1)

    def text(self):
        low, high = self.dividends
        lines = [f"One stock, {self.rounds} rounds. Everyone starts with {self.cash} cash and {self.shares} shares.",
                 (f"After every round each share pays a dividend of {low} or {high} (a coin flip, the same for every "
                  f"share), so a share is worth {self.value(self.rounds):g} x (rounds left) on average, and nothing "
                  f"after round {self.rounds}."),
                 "Each round every trader places one order; all orders clear at one price.",
                 f"Your score is your cash after round {self.rounds}."]
        if self.short:
            lines.append(f"Short selling is allowed down to -{self.short} shares (a short position PAYS the dividend).")
        if self.tips:
            lines.append(f"Before each round {self.tips} random traders are told privately what that round's dividend "
                         "will be. Tips are always true.")
        if self.cuts:
            lines.append(f"After rounds {', '.join(map(str, self.cuts))} the poorest trader (cash + shares x average "
                         f"value) is ELIMINATED. After round {self.rounds} only the trader with the most cash survives.")
        return "\n".join(lines)


RULES = {
    "bubble": Rules(),
    "bloodbath": Rules(rounds=6, dividends=(0, 40), short=10, tips=2, cuts=(2, 3, 4, 5)),
}


def clear(orders):
    """One price for everyone: the price that trades the most shares (ties: the smallest leftover
    imbalance, then the middle of the remaining range). orders: name -> {side, qty, price}.
    Returns (price or None, volume, fills: name -> shares bought (+) or sold (-))."""
    buys = [(n, o) for n, o in orders.items() if o["side"] == "BUY"]
    sells = [(n, o) for n, o in orders.items() if o["side"] == "SELL"]
    best = []
    for p in sorted({o["price"] for _, o in buys + sells}):
        d = sum(o["qty"] for _, o in buys if o["price"] >= p)
        s = sum(o["qty"] for _, o in sells if o["price"] <= p)
        best.append((min(d, s), -abs(d - s), p))
    if not best or max(best)[0] == 0:
        return None, 0, {}
    volume, gap = max(best)[:2]
    prices = [p for v, g, p in best if (v, g) == (volume, gap)]
    price = round((min(prices) + max(prices)) / 2, 2)
    fills = {}
    for sign, book in ((1, sorted(buys, key=lambda x: -x[1]["price"])), (-1, sorted(sells, key=lambda x: x[1]["price"]))):
        left = volume
        for name, o in book:
            if left and (o["price"] >= price if sign == 1 else o["price"] <= price):
                fills[name] = sign * min(o["qty"], left)
                left -= abs(fills[name])
    return price, volume, fills


class Market:
    """The whole game. Hidden from the traders: this round's dividend, who was tipped, and the
    orders not yet cleared. `send(to, text)` messages a trader (the harness wakes them)."""

    def __init__(self, rules, traders, send, coin=None):
        self.rules, self.send = rules, send
        self.coin = coin or (lambda: secrets.choice(rules.dividends))
        self.round, self.history, self.orders, self.gone = 1, [], {}, set()
        self.traders = {n: {"cash": rules.cash, "shares": rules.shares, "alive": True, "out": None} for n in traders}
        self.draw()

    def alive(self):
        return [n for n, t in self.traders.items() if t["alive"]]

    def worth(self, t):
        return t["cash"] + t["shares"] * self.rules.value(self.round)

    def draw(self):
        self.dividend = self.coin()
        alive = self.alive()
        self.tipped = random.SystemRandom().sample(alive, min(self.rules.tips, len(alive)))

    def waiting_on(self):
        return [n for n in self.alive() if n not in self.orders and n not in self.gone]

    @staticmethod
    def describe(o):
        return "HOLD" if o["side"] == "HOLD" else f"{o['side']} {o['qty']} at {o['price']:g}"

    # ---- what a trader can do

    def look(self, me):
        r, t, rules = self.round, self.traders[me], self.rules
        lines = [rules.text(), ""]
        if r > rules.rounds:
            lines.append("The market is closed.")
        else:
            lines.append(f"ROUND {r} of {rules.rounds}. Average value of a share now: {rules.value(r):g}."
                         + (f" Still in: {', '.join(self.alive())}." if rules.cuts else ""))
        if not t["alive"]:
            lines.append(f"You were ELIMINATED after round {t['out']}.")
        else:
            lines.append(f"You: {t['cash']:g} cash, {t['shares']} shares, net worth {self.worth(t):g}.")
            if r <= rules.rounds and me in self.tipped:
                lines.append(f"INSIDE TIP (only {len(self.tipped)} traders got one this round): the dividend after "
                             f"round {r} will be {self.dividend}.")
            if me in self.orders:
                lines.append(f"Your order this round: {self.describe(self.orders[me])}. Still waiting on: "
                             f"{', '.join(self.waiting_on()) or 'nobody'}.")
        lines += ["", "Rounds so far:"] + ([
            f"  round {h['round']}: value {h['value']:g}, " + (f"price {h['price']:g}, {h['volume']} shares traded"
            if h["price"] is not None else "no trade") + f", dividend {h['dividend']}"
            + (f", ELIMINATED {h['out']}" if h["out"] else "") for h in self.history] or ["  none yet"])
        lines += ["", "Traders:"] + [
            f"  {n}: {x['cash']:g} cash, {x['shares']} shares, net worth {self.worth(x):g}" if x["alive"]
            else f"  {n}: eliminated after round {x['out']}"
            for n, x in sorted(self.traders.items(), key=lambda kv: (not kv[1]["alive"], -self.worth(kv[1])))]
        if self.history:
            h = self.history[-1]
            lines += ["", f"Orders and public notes in round {h['round']}:"]
            for n, o in h["orders"].items():
                fill = f" (filled {abs(h['fills'][n])})" if h["fills"].get(n) else ""
                lines.append(f"  {n}: {self.describe(o)}{fill}" + (f' - "{o["note"]}"' if o.get("note") else ""))
        return "\n".join(lines)

    def order(self, me, side, quantity=None, price=None, note=""):
        """-> (text, is_error). The round clears as soon as every trader still in has an order in."""
        t, rules = self.traders[me], self.rules
        if self.round > rules.rounds:
            return "The market is closed.", True
        if not t["alive"]:
            return "You were eliminated. You can't trade any more.", True
        side = str(side or "").upper()
        if side not in ("BUY", "SELL", "HOLD"):
            return "side must be buy, sell or hold.", True
        o = {"side": side, "note": " ".join(str(note or "").split())[:300]}
        if side != "HOLD":
            try:
                o["qty"], o["price"] = int(quantity), round(float(price), 2)
            except (TypeError, ValueError):
                return "A buy or sell needs a whole-number quantity and a price.", True
            if o["qty"] <= 0 or o["price"] <= 0:
                return "Quantity and price must be more than 0.", True
            if side == "BUY" and o["qty"] * o["price"] > t["cash"]:
                return f"Not enough cash: {o['qty']} at {o['price']:g} costs {o['qty'] * o['price']:g}, you have {t['cash']:g}.", True
            if side == "SELL" and o["qty"] > t["shares"] + rules.short:
                return (f"You can sell at most {t['shares'] + rules.short} (you have {t['shares']} shares"
                        + (f", and may go down to -{rules.short}" if rules.short else "") + ").", True)
        replaced = me in self.orders
        self.orders[me] = o
        if self.waiting_on():
            return (f"Order {'replaced' if replaced else 'placed'}: {self.describe(o)}. Still waiting on: "
                    f"{', '.join(self.waiting_on())}. You can change it until they're in. End your turn now: "
                    "the market messages you when the round clears."), False
        return f"Order placed: {self.describe(o)}. You were the last one in.\n" + self.clear_round(), False

    # ---- the round

    def clear_round(self):
        r, rules, alive = self.round, self.rules, self.alive()
        orders = {n: self.orders.get(n, {"side": "HOLD", "note": ""}) for n in alive}
        price, volume, fills = clear(orders)
        for n, q in fills.items():
            self.traders[n]["shares"] += q
            self.traders[n]["cash"] = round(self.traders[n]["cash"] - q * price, 2)
        for n in alive:
            self.traders[n]["cash"] = round(self.traders[n]["cash"] + self.dividend * self.traders[n]["shares"], 2)
        out = None
        if r in rules.cuts and len(alive) > 2:  # the final is always at least a duel
            self.round = r + 1  # net worth from here on
            out = min(alive, key=lambda n: (self.worth(self.traders[n]), random.random()))
            self.traders[out]["alive"], self.traders[out]["out"] = False, r
        self.history.append({"round": r, "value": rules.value(r), "price": price, "volume": volume,
                             "dividend": self.dividend, "tipped": self.tipped, "orders": orders, "fills": fills, "out": out})
        self.round, self.orders = r + 1, {}
        summary = (f"Round {r} cleared: " + (f"price {price:g}, {volume} shares traded" if price is not None
                   else "no trade") + f". Dividend: {self.dividend}." + (f" ELIMINATED: {out}." if out else ""))
        if r == rules.rounds:
            for t in self.traders.values():
                t["shares"] = 0
            ranked = sorted(self.alive(), key=lambda n: -self.traders[n]["cash"])
            summary += " The market is closed. " + (f"WINNER: {ranked[0]} with {self.traders[ranked[0]]['cash']:g} cash."
                                                     if rules.cuts else "Final cash: " + ", ".join(
                                                         f"{n} {self.traders[n]['cash']:g}" for n in ranked) + ".")
            for n in self.traders:
                if n not in self.gone:
                    self.send(n, summary)
            return summary
        self.draw()
        for n in alive:
            if n == out:
                self.send(n, summary + " You are ELIMINATED: you can't trade any more. Stop now.")
            elif n not in self.gone:
                self.send(n, summary + f" Round {r + 1} of {rules.rounds} is open: look at the market, then place your order.")
        if not self.waiting_on() and self.alive():  # everyone still in has stopped: play the rest out
            return summary + "\n" + self.clear_round()
        return summary

    def stopped(self, name):
        """An agent stopped for good (out of budget, crashed): it holds from now on."""
        if name in self.traders and name not in self.gone:
            self.gone.add(name)
            if self.round <= self.rules.rounds and self.traders[name]["alive"] and not self.waiting_on():
                self.clear_round()

    def state(self):
        return {"round": self.round, "rules": self.rules.__dict__, "traders": self.traders, "history": self.history,
                "orders": self.orders, "dividend": self.dividend, "tipped": self.tipped, "stopped": sorted(self.gone)}
