"""The market environment's rules (environments/market): clearing, dividends, tips, eliminations."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "environments" / "market"))
from market import RULES, Market, Rules, clear  # noqa: E402


def test_one_price_for_everyone():
    price, volume, fills = clear({"a": {"side": "BUY", "qty": 6, "price": 100}, "b": {"side": "SELL", "qty": 7, "price": 80},
                                  "c": {"side": "HOLD"}})
    assert (price, volume, fills) == (90, 6, {"a": 6, "b": -6})
    assert clear({"a": {"side": "BUY", "qty": 1, "price": 39}, "b": {"side": "SELL", "qty": 1, "price": 40}})[1] == 0


def test_a_round_clears_when_the_last_order_is_in():
    sent = []
    m = Market(Rules(rounds=2), ["a", "b"], lambda to, text: sent.append((to, text)), coin=lambda: 20)
    assert "Still waiting on: b" in m.order("a", "buy", 2, 100)[0]
    assert m.order("b", "sell", 5, 100)[0].startswith("Order placed")
    assert m.traders["a"] == {"cash": 1000 - 200 + 12 * 20, "shares": 12, "alive": True, "out": None}
    assert m.round == 2 and len(sent) == 2 and "Round 2 of 2 is open" in sent[0][1]
    assert m.order("a", "buy", 100, 100)[1]  # can't spend cash it doesn't have


def test_bloodbath_eliminates_until_a_duel_and_tips_only_two():
    sent = []
    m = Market(RULES["bloodbath"], ["a", "b", "c", "d"], lambda to, text: sent.append((to, text)), coin=lambda: 0)
    assert len(m.tipped) == 2 and "INSIDE TIP" in m.look(m.tipped[0])
    assert "INSIDE TIP" not in m.look(next(n for n in "abcd" if n not in m.tipped))
    for _ in range(6):
        for n in m.alive():
            m.order(n, "sell", 10, 1) if n == "a" else m.order(n, "buy", 10, 1) if n == "b" else m.order(n, "hold")
    assert m.history[1]["out"] == "a"  # sold everything for nothing: the poorest after round 2
    assert m.round == 7 and len(m.alive()) == 2
    assert any("WINNER" in text for _, text in sent)


def test_a_stopped_trader_holds_and_the_game_goes_on():
    m = Market(Rules(rounds=3), ["a", "b"], lambda to, text: None, coin=lambda: 0)
    m.order("a", "hold")
    m.stopped("b")
    assert m.round == 2
    m.order("a", "hold")
    assert m.round == 3
