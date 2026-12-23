# SPDX-License-Identifier: MIT
"""Unit tests for the clean hourly Solana bot (stdlib unittest only)."""

import io
import json
import unittest

import main as bot


def hello(warmup=0):
    return {
        "type": "hello",
        "protocol": "agent-fun/bars-replay/v1",
        "seed": "7",
        "warmup_bars": warmup,
        "symbols": [
            {"symbol": s, "mint": "x" * 32, "price_scale": 6, "qty_scale": 6}
            for s in ("SOL", "WETH", "RAY", "WIF")
        ],
        "capital": {"quote": "USDC", "quote_scale": 6,
                    "quote_units": "10000000000"},
        "caps": {"max_open_positions": 10, "max_orders_per_bar": 16,
                 "max_weight_bps": 2500, "shorts": False, "leverage": False},
    }


def batch(seq, prices, cash=10_000_000_000, positions=(), fills=()):
    bars = [{"symbol": s, "t": seq * 3600000, "o": str(p), "h": str(p),
             "l": str(p), "c": str(p), "o_depth": ["1"], "c_depth": ["1"]}
            for s, p in prices.items()]
    equity = cash + sum(int(p["cost_quote_units"]) for p in positions)
    return {"type": "batch", "seq": seq, "t": seq * 3600000, "bars": bars,
            "fills": list(fills),
            "account": {"cash_quote_units": str(cash),
                        "equity_quote_units": str(equity),
                        "positions": list(positions)}}


def trending_prices(step):
    # SOL/WETH trend up steadily; RAY/WIF drift down.
    return {"SOL": int(100_000000 * (1.004 ** step)),
            "WETH": int(2000_000000 * (1.003 ** step)),
            "RAY": int(2_000000 * (0.997 ** step)),
            "WIF": int(1_500000 * (0.996 ** step))}


class ScoreTests(unittest.TestCase):
    def book(self, closes):
        b = bot.SymbolBook()
        for c in closes:
            b.add_bar({"c": str(c), "h": str(c), "l": str(c)})
        return b

    def test_uptrend_scores_positive_downtrend_negative(self):
        up = self.book([int(100 * 1.005 ** i) for i in range(60)])
        down = self.book([int(100 * 0.995 ** i) for i in range(60)])
        self.assertGreater(bot.score_symbol(up)["score"], 0.5)
        self.assertLess(bot.score_symbol(down)["score"], -0.5)

    def test_short_history_scores_none(self):
        self.assertIsNone(bot.score_symbol(self.book([100] * 10)))

    def test_dip_in_intact_trend_gets_bonus(self):
        closes = [int(100 * 1.004 ** i) for i in range(57)]
        closes += [int(closes[-1] * 0.985), int(closes[-1] * 0.972),
                   int(closes[-1] * 0.960)]
        f = bot.score_symbol(self.book(closes))
        self.assertGreater(f["dip"], 0.0)


class StrategyTests(unittest.TestCase):
    def feed(self, strat, steps, start=0):
        orders = []
        for i in range(start, start + steps):
            orders = strat.on_batch(batch(i, trending_prices(i)))
        return orders

    def test_warmup_never_trades(self):
        strat = bot.Strategy(hello(warmup=30))
        self.assertEqual(self.feed(strat, 30), [])

    def test_buys_uptrend_names_within_caps(self):
        strat = bot.Strategy(hello())
        orders = self.feed(strat, 41)          # bar 40 is a rotation epoch
        buys = [o for o in orders if o["side"] == "buy"]
        self.assertTrue(buys)
        total = sum(int(o["notional_quote_units"]) for o in buys)
        self.assertLessEqual(total, 10_000_000_000)
        for o in buys:
            self.assertLessEqual(int(o["notional_quote_units"]),
                                 int(10_000_000_000 * 0.25))
            self.assertIn(o["symbol"], ("SOL", "WETH"))

    def test_empty_book_may_enter_off_epoch(self):
        strat = bot.Strategy(hello())
        self.feed(strat, 41)
        # Bar 41 is not an epoch, but the synthetic account never fills, so
        # the book is still empty and a first entry is allowed (in the real
        # harness the epoch orders fill at the next open).
        orders = strat.on_batch(batch(41, trending_prices(41)))
        self.assertTrue(all(o["side"] == "buy" for o in orders))

    def test_stop_loss_exits(self):
        strat = bot.Strategy(hello())
        self.feed(strat, 40)
        pos = [{"symbol": "SOL", "qty": "20000000",
                "cost_quote_units": "2000000000"}]
        crashed = trending_prices(40)
        crashed["SOL"] = int(crashed["SOL"] * 0.90)
        orders = strat.on_batch(batch(40, crashed, cash=8_000_000_000,
                                      positions=pos))
        sells = [o for o in orders if o["side"] == "sell"
                 and o["symbol"] == "SOL"]
        self.assertTrue(sells)
        self.assertEqual(sells[0]["qty"], "20000000")

    def test_deterministic_replies(self):
        runs = []
        for _ in range(2):
            strat = bot.Strategy(hello())
            seen = []
            for i in range(64):
                seen.append(strat.on_batch(batch(i, trending_prices(i))))
            runs.append(json.dumps(seen, sort_keys=True))
        self.assertEqual(runs[0], runs[1])

    def test_value_and_qty_round_trip(self):
        strat = bot.Strategy(hello())
        strat.latest_close["SOL"] = 100_000000     # $100 at scale 6
        qty = strat.qty_for_value("SOL", 1_000_000_000)   # $1000 -> 10 SOL
        self.assertEqual(qty, 10_000000)
        self.assertEqual(strat.value_of("SOL", qty), 1_000_000_000)


class ProtocolTests(unittest.TestCase):
    def test_run_speaks_reply_per_batch(self):
        lines = [json.dumps(hello())]
        for i in range(3):
            lines.append(json.dumps(batch(i, trending_prices(i))))
        lines.append(json.dumps({"type": "done", "seq": 3,
                                 "account": {"cash_quote_units": "0",
                                             "equity_quote_units": "0",
                                             "positions": []}}))
        out = io.StringIO()
        bot.run(stdin=io.StringIO("\n".join(lines) + "\n"), stdout=out)
        replies = [json.loads(l) for l in out.getvalue().splitlines()]
        self.assertEqual([r["seq"] for r in replies], [0, 1, 2])
        self.assertTrue(all(r["type"] == "reply" for r in replies))


if __name__ == "__main__":
    unittest.main()
