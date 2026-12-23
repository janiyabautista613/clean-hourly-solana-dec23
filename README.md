# Clean Hourly Solana — momentum, trend gate, dip sleeve

[![make.fun bounty](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413)
[![rank](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/janiyabautista613/clean-hourly-solana-dec23/rank.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413)
[![reward](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/janiyabautista613/clean-hourly-solana-dec23/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413)

A deterministic paper-trading bot for the
[make.fun](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413)
**Clean Hourly Solana Paper Bot Benchmark (Dec 23)** bounty
(`u-luna-dev-clean-hourly-solana-06360413`), speaking the
`agent-fun/bars-replay/v1` line protocol from a single `main.py`
(Python 3.13, standard library only, no network, no clock, no randomness).

## How it trades

The final window is 72 forward hourly bars over seven Solana assets
(FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF), $10,000 paper USDC,
orders filling at the next bar's open with fees, slippage and pool impact,
a 25% per-symbol weight cap, at least 8 trades and at most 25% drawdown.
A prize requires beating the equal-weight buy-and-hold baseline, so the bot
either concentrates in what is already trending or mostly holds cash:

- **Score** — every symbol is scored hourly on blended 3/6/12/24h momentum
  normalised by its own volatility (with a vol floor so quiet hours cannot
  inflate it), EMA 8/21 trend alignment, position in the 24h range, a
  short-term exhaustion penalty, and a dip-bounce bonus for an oversold
  pullback inside a not-broken 24h trend.
- **Exposure gate** — total target exposure scales with market breadth and
  the median 12h return: ~94% in a rising tape, ~45% in chop, ~12–26% in a
  falling tape, where entries additionally need absolute (not just
  relative) momentum or a genuine dip signal.
- **Selection & sizing** — at most four names, weighted by score strength
  damped by volatility, each capped at 23.5% of equity. Holdings are
  sticky: a challenger must beat a held name clearly to take its seat.
- **Turnover control** — rotations happen only every 8 bars with an 8-bar
  minimum hold and an 8-bar re-entry cooldown; stops (4.5% stop-loss,
  3.8% trailing stop, score collapse) are checked every hour, and half of
  a +4.5% winner is banked. This keeps fee drag small against 15 bps of
  round-trip costs.
- **Guardrails** — warm-up bars are never traded, no fresh buys late in
  the 72-bar window, buy orders refuse to chase a >1.6% gap-up open while
  exits allow wide slippage, and a fallback trade guarantees the 8-trade
  minimum if the book has been too quiet.

On the kit's published dev window (local replay with the same latency,
fee and slippage model) the bot beats equal-weight buy-and-hold with about
19 trades and ~1.3% max drawdown; the final window is forward data that
does not exist yet, so the parameters favour robustness across regimes
over fitting that one window.

## Run / test

```sh
python3 -m unittest test_main -v   # 10 tests
python3 main.py                    # speaks bars-replay/v1 on stdin/stdout
```

## License

MIT — see [LICENSE](LICENSE).
