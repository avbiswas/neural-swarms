"""The market as an environment: two tools, and the round clears itself.

    environment:
      name: market
      command: [python3, server.py, --game, bloodbath]    # or bubble (see market.py)

Traders see the market with look and trade with order. The dividend, the tips and orders not
yet cleared live here, where no agent can read them. Everything is also written to state.json
in this environment's folder in the run, for you.
"""
import json
import sys
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parent.parent)]
from market import RULES, Market  # noqa: E402
from mcp import args, send, serve, show  # noqa: E402

TOOLS = [
    {"name": "look",
     "description": "See the market: the rules, the round, the average value of a share, your cash and shares, your "
                    "inside tip if you got one, everyone's holdings, every past round, and last round's orders and "
                    "public notes. Call it at the start of every round.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "order",
     "description": "Your one order for this round. You can replace it until the round clears, which happens as soon "
                    "as every trader still in has an order in. All orders clear at one price: a buy fills if that "
                    "price is at or below yours, a sell if it is at or above yours. Then end your turn: the market "
                    "messages you when the next round opens.",
     "inputSchema": {"type": "object", "properties": {
         "side": {"type": "string", "enum": ["buy", "sell", "hold"]},
         "quantity": {"type": "integer", "minimum": 1, "description": "shares (not for hold)"},
         "price": {"type": "number", "exclusiveMinimum": 0, "description": "your limit price (not for hold)"},
         "note": {"type": "string", "maxLength": 300,
                  "description": "optional: a public note, shown to every trader after the round clears"}},
         "required": ["side"]}},
]


def main():
    a = args(lambda p: p.add_argument("--game", choices=sorted(RULES), default="bloodbath"))
    market = Market(RULES[a.game], a.agents, send)

    def save():
        (a.dir / "state.json").write_text(json.dumps(market.state(), indent=1))
        show(market.state())  # view.html draws it

    def call(me, tool, given):
        if me not in market.traders:
            return "You are not a trader in this market.", True
        if tool == "look":
            return market.look(me), False
        result = market.order(me, given.get("side"), given.get("quantity"), given.get("price"), given.get("note"))
        save()
        return result

    def stopped(agent):
        market.stopped(agent)
        save()

    save()
    serve("market", TOOLS, call, stopped)


if __name__ == "__main__":
    main()
