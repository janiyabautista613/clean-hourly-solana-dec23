# SPDX-License-Identifier: MIT
"""Clean Hourly Solana paper bot: cross-sectional momentum with a trend gate.

Protocol: agent-fun/bars-replay/v1 (newline JSON on stdin/stdout).
Decisions use only bars already received; orders fill at the next bar's open
under the harness model (1-bar latency, fees, slippage, pool impact).

Idea, in one paragraph: over a 72-hour forward window the equal-weight
buy-and-hold baseline is beaten either by concentrating in the assets that
are already trending (when the tape is rising) or by mostly holding cash
(when it is falling).  So each hour every symbol is scored on multi-horizon
momentum normalised by its own volatility, plus trend alignment; the best
few positive scores get target weights (capped per symbol), total exposure
scales with market breadth/trend, and positions are cut on a trailing stop
or when their score collapses.  Hysteresis and cooldowns keep turnover --
and therefore fees -- low.  Fully deterministic: no clock, no randomness,
no environment reads.
"""

import json
import math
import sys

# --------------------------------------------------------------------------
# Tunables (chosen for robustness across regimes, not fitted to one window)
# --------------------------------------------------------------------------
MAX_WEIGHT = 0.235          # per-symbol cap, safely under the 25% harness cap
MAX_NAMES = 4               # concentrate; equal-weight is the baseline to beat
MIN_SCORE = 0.85            # minimum composite score to open a position
REBALANCE_BAND = 0.06       # ignore target drifts smaller than 6% of equity
COOLDOWN_BARS = 8           # bars to wait before re-entering a sold symbol
EPOCH_BARS = 8              # rotations only every 8 bars (stops run hourly)
MIN_HOLD_BARS = 8           # no discretionary exit before this holding age
STOP_LOSS = -0.045          # exit if down 4.5% from average cost
TRAIL_STOP = -0.038         # exit if down 3.8% from the peak since entry
MIN_TRADE_FRAC = 0.012      # skip orders under 1.2% of equity (fee drag)
BUY_SLIPPAGE_BPS = 160      # refuse to chase a >1.6% gap-up open
SELL_SLIPPAGE_BPS = 500     # exits should almost always fill
LATE_BAR = 69               # scored bars are a 72h window: no fresh buys late
FORCE_TRADE_BAR = 40        # by here, make sure the 8-trade guardrail is met
FORCE_MIN_TRADES = 8


def _ema(values, span):
    if not values:
        return None
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1.0 - k)
    return out


def _stdev(values):
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    return math.sqrt(sum((v - mean) ** 2 for v in values) / (len(values) - 1))


def _ret(closes, bars):
    if len(closes) <= bars or closes[-1 - bars] <= 0:
        return 0.0
    return closes[-1] / closes[-1 - bars] - 1.0


class SymbolBook:
    """Price history and per-position bookkeeping for one symbol."""

    __slots__ = ("closes", "highs", "lows", "peak_since_entry", "last_trade_seq",
                 "entry_seq")

    def __init__(self):
        self.closes = []
        self.highs = []
        self.lows = []
        self.peak_since_entry = None
        self.last_trade_seq = -10 ** 9
        self.entry_seq = None

    def add_bar(self, bar):
        # Prices are integer strings at the symbol's price_scale; ratios are
        # scale-free, so raw integers are fine for every feature below.
        self.closes.append(float(int(bar["c"])))
        self.highs.append(float(int(bar["h"])))
        self.lows.append(float(int(bar["l"])))
        if len(self.closes) > 240:
            del self.closes[:-240]
            del self.highs[:-240]
            del self.lows[:-240]


def score_symbol(book):
    """Composite momentum/trend score; roughly in 'sigmas', >0 is bullish."""
    closes = book.closes
    if len(closes) < 25:
        return None
    hourly = [closes[i] / closes[i - 1] - 1.0
              for i in range(max(1, len(closes) - 24), len(closes))
              if closes[i - 1] > 0]
    # A generous vol floor: quiet hours must not inflate the score, because
    # the next 72 hours need not stay quiet.
    vol = max(_stdev(hourly), 0.004)
    mom = (0.25 * _ret(closes, 3) + 0.35 * _ret(closes, 6)
           + 0.25 * _ret(closes, 12) + 0.15 * _ret(closes, 24))
    # Expected stdev of the blended horizon is a few hourly vols.
    mom_z = mom / (vol * 3.2)
    ema_fast = _ema(closes[-30:], 8)
    ema_slow = _ema(closes[-40:], 21)
    trend = 0.0
    if ema_fast and ema_slow:
        trend += 0.45 if ema_fast > ema_slow else -0.45
        trend += max(-0.6, min(0.6, (closes[-1] / ema_slow - 1.0) / (vol * 6.0)))
    # Recent strength vs the 24h range: near highs confirms, near lows warns.
    hi = max(book.highs[-24:])
    lo = min(book.lows[-24:])
    range_pos = (closes[-1] - lo) / (hi - lo) if hi > lo else 0.5
    range_term = (range_pos - 0.5) * 0.5
    # Short-term exhaustion: a vertical last 3 hours often mean-reverts.
    spike = _ret(closes, 3)
    exhaustion = -0.35 if spike > vol * 5.0 else 0.0
    # Dip-bounce sleeve: an oversold pullback inside a not-broken 24h trend
    # is a buy on hourly crypto, while a dip in a collapsing trend is not.
    dip = 0.0
    ret24 = _ret(closes, 24)
    if spike < -max(0.012, vol * 2.2) and ret24 > -0.03:
        dip = min(0.9, (-spike) / (vol * 6.0))
    elif _ret(closes, 6) < -max(0.02, vol * 3.5) and ret24 > -0.02:
        dip = 0.45
    return {
        "score": mom_z + trend + range_term + exhaustion + dip,
        "vol": vol,
        "ret12": _ret(closes, 12),
        "ret6": _ret(closes, 6),
        "above_slow": bool(ema_slow and closes[-1] > ema_slow),
        "dip": dip,
    }


class Strategy:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.caps = hello.get("caps", {})
        self.max_orders = int(self.caps.get("max_orders_per_bar", 16))
        self.max_weight_bps = int(self.caps.get("max_weight_bps", 2500))
        self.warmup = int(hello.get("warmup_bars", 0) or 0)
        self.books = {s: SymbolBook() for s in self.symbols}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}       # symbol -> {"qty": int, "cost": int}
        self.latest_close = {}    # symbol -> int (raw price units)
        self.seq = -1
        self.fills_seen = 0
        self._cid = 0

    # -- account helpers ----------------------------------------------------
    def value_of(self, symbol, qty):
        price = self.latest_close.get(symbol)
        if not price or qty <= 0:
            return 0
        meta = self.meta[symbol]
        return (qty * price * 10 ** self.quote_scale
                // 10 ** (int(meta["qty_scale"]) + int(meta["price_scale"])))

    def qty_for_value(self, symbol, value):
        price = self.latest_close.get(symbol)
        if not price or value <= 0:
            return 0
        meta = self.meta[symbol]
        return (value * 10 ** (int(meta["qty_scale"]) + int(meta["price_scale"]))
                // (price * 10 ** self.quote_scale))

    def _next_id(self):
        self._cid += 1
        return "o%d" % self._cid

    # -- main decision ------------------------------------------------------
    def on_batch(self, batch):
        self.seq = int(batch["seq"])
        for bar in batch.get("bars", []):
            sym = bar["symbol"]
            if sym in self.books:
                self.books[sym].add_bar(bar)
                self.latest_close[sym] = int(bar["c"])
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: {"qty": int(p["qty"]), "cost": int(p["cost_quote_units"])}
            for p in account.get("positions", [])
        }
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.fills_seen += 1
                book = self.books.get(fill.get("symbol"))
                if book is not None:
                    book.last_trade_seq = self.seq
                    if fill.get("side") == "buy" and book.entry_seq is None:
                        book.entry_seq = self.seq
                        book.peak_since_entry = self.latest_close.get(fill["symbol"])
        # Track peaks / clear entry state for flat symbols.
        for sym, book in self.books.items():
            if sym in self.positions:
                close = self.latest_close.get(sym)
                if close and (book.peak_since_entry is None
                              or close > book.peak_since_entry):
                    book.peak_since_entry = close
                if book.entry_seq is None:
                    book.entry_seq = self.seq
                    book.peak_since_entry = self.latest_close.get(sym)
            else:
                book.entry_seq = None
                book.peak_since_entry = None

        if self.seq < self.warmup:
            return []                       # warm-up: orders are rejected
        scored_bar = self.seq - self.warmup
        if self.equity <= 0:
            return []

        feats = {}
        for sym in self.symbols:
            f = score_symbol(self.books[sym])
            if f is not None:
                feats[sym] = f
        if not feats:
            return []

        targets = self._targets(feats)
        orders = self._orders(targets, feats, scored_bar)
        return orders[: self.max_orders]

    def _exposure(self, feats):
        """Total target exposure from market breadth and median trend."""
        rets12 = sorted(f["ret12"] for f in feats.values())
        median12 = rets12[len(rets12) // 2]
        breadth = (sum(1 for f in feats.values() if f["above_slow"])
                   / max(1, len(feats)))
        if median12 > 0.012 and breadth >= 0.55:
            return 0.94                     # rising tape: be invested
        if median12 > 0.004 and breadth >= 0.4:
            return 0.72
        if median12 > -0.004:
            return 0.45                     # choppy: under half, best names
        if median12 > -0.018:
            return 0.26                     # falling: mostly cash
        return 0.12                         # washout: only a standout long

    def _targets(self, feats):
        ranked = sorted(feats.items(), key=lambda kv: (-kv[1]["score"], kv[0]))
        exposure = self._exposure(feats)
        # In a falling tape demand a much stronger signal to hold anything.
        threshold = MIN_SCORE if exposure >= 0.45 else MIN_SCORE + 0.7
        # Absolute-momentum gate as well as a relative score: in a falling
        # tape the "best" symbol is often just falling slowest.
        eligible = [(s, f) for s, f in ranked
                    if f["score"] >= threshold
                    and (f["ret12"] > 0.0 or f["ret6"] > 0.004
                         or f.get("dip", 0.0) >= 0.4)]
        picks = eligible[:MAX_NAMES]
        # Stickiness: an existing holding keeps its seat unless a challenger
        # beats it clearly, so hourly score noise cannot churn the book.
        pick_syms = {s for s, _ in picks}
        for sym in sorted(self.positions):
            if sym in pick_syms or sym not in feats:
                continue
            if feats[sym]["score"] <= 0.0:
                continue
            if len(picks) < MAX_NAMES:
                picks.append((sym, feats[sym]))
                pick_syms.add(sym)
            else:
                weakest = min(picks, key=lambda kv: kv[1]["score"])
                if weakest[0] not in self.positions and \
                        feats[sym]["score"] > weakest[1]["score"] - 0.8:
                    picks.remove(weakest)
                    picks.append((sym, feats[sym]))
                    pick_syms.discard(weakest[0])
                    pick_syms.add(sym)
        if not picks:
            return {}
        # Weight by score strength, damped by volatility (risk parity tilt).
        raw = {}
        for sym, f in picks:
            strength = max(f["score"] - threshold + 0.6, 0.25)
            raw[sym] = strength / (0.006 + f["vol"])
        total_raw = sum(raw.values())
        cap = min(MAX_WEIGHT, self.max_weight_bps / 10000.0 - 0.012)
        targets = {}
        remaining = exposure
        # Water-fill under the per-symbol cap.
        pool = dict(raw)
        while pool and remaining > 1e-9:
            pool_total = sum(pool.values())
            capped = []
            for sym in sorted(pool):
                w = remaining * pool[sym] / pool_total
                if w >= cap:
                    targets[sym] = cap
                    remaining -= cap
                    capped.append(sym)
            if not capped:
                for sym in sorted(pool):
                    targets[sym] = remaining * pool[sym] / pool_total
                break
            for sym in capped:
                del pool[sym]
        return {s: w for s, w in targets.items() if w >= 0.03}

    def _orders(self, targets, feats, scored_bar):
        equity = float(self.equity)
        min_trade = max(int(equity * MIN_TRADE_FRAC), 1_000_000)
        sells, buys = [], []
        held_value = {}
        for sym, pos in self.positions.items():
            held_value[sym] = self.value_of(sym, pos["qty"])

        # --- exits and trims first (their proceeds do not fund same-bar buys)
        for sym in sorted(self.positions):
            pos = self.positions[sym]
            value = held_value[sym]
            if value <= 0:
                continue
            book = self.books[sym]
            close = self.latest_close.get(sym)
            pnl = (value / pos["cost"] - 1.0) if pos["cost"] > 0 else 0.0
            from_peak = (close / book.peak_since_entry - 1.0
                         if close and book.peak_since_entry else 0.0)
            score = feats.get(sym, {}).get("score", -9.0)
            target_value = targets.get(sym, 0.0) * equity
            age = self.seq - book.entry_seq if book.entry_seq is not None else 99
            epoch = (scored_bar % EPOCH_BARS == 0)
            # Stops run every hour; discretionary rotation only on epochs
            # and only after a minimum hold, which caps turnover hard.
            hard_exit = (
                pnl <= STOP_LOSS
                or (from_peak <= TRAIL_STOP and pnl < 0.005)
                or score <= -1.25
                or (epoch and age >= MIN_HOLD_BARS and sym not in targets)
                or (epoch and age >= MIN_HOLD_BARS and score <= -0.35)
            )
            if pnl >= 0.045 and age >= 4 \
                    and self.seq - book.last_trade_seq >= EPOCH_BARS:
                # Bank half of a strong winner; the rest rides the trail.
                sells.append(self._sell(sym, max(pos["qty"] // 2, 1)))
            elif hard_exit:
                if age < 1 and pnl > STOP_LOSS:
                    continue                # just bought; let it settle a bar
                sells.append(self._sell(sym, pos["qty"]))
            elif epoch and value - target_value > REBALANCE_BAND * equity:
                excess = int(value - target_value)
                qty = min(pos["qty"], self.qty_for_value(sym, excess))
                if qty > 0 and excess >= min_trade:
                    sells.append(self._sell(sym, qty))

        sold_syms = {o["symbol"] for o in sells}
        # --- entries and top-ups, best score first, on rotation epochs only
        # (bar 0 included), plus a first entry whenever the book is empty.
        epoch = (scored_bar % EPOCH_BARS == 0) or not self.positions
        if scored_bar <= LATE_BAR and epoch:
            cash_left = self.cash
            ranked_targets = sorted(
                targets.items(),
                key=lambda kv: (-feats.get(kv[0], {}).get("score", 0.0), kv[0]))
            for sym, weight in ranked_targets:
                if sym in sold_syms:
                    continue
                book = self.books[sym]
                if sym not in self.positions \
                        and self.seq - book.last_trade_seq < COOLDOWN_BARS:
                    continue
                target_value = weight * equity
                current = held_value.get(sym, 0)
                deficit = int(target_value - current)
                if deficit < min_trade:
                    continue
                if current == 0 and deficit < REBALANCE_BAND * equity:
                    continue                # too small to bother opening
                spend = min(deficit, cash_left)
                # Respect the harness weight cap with headroom for the gap.
                cap_value = int(equity * (self.max_weight_bps / 10000.0 - 0.012))
                spend = min(spend, max(cap_value - current, 0))
                if spend < min_trade:
                    continue
                buys.append({
                    "side": "buy",
                    "client_id": self._next_id(),
                    "symbol": sym,
                    "notional_quote_units": str(spend),
                    "max_slippage_bps": BUY_SLIPPAGE_BPS,
                })
                cash_left -= spend
                if cash_left < min_trade:
                    break

        orders = sells + buys
        # --- guardrail insurance: at least 8 filled trades
        if (scored_bar >= FORCE_TRADE_BAR and self.fills_seen < FORCE_MIN_TRADES
                and not orders):
            orders = self._force_trade(feats, min_trade)
        return orders

    def _sell(self, symbol, qty):
        return {
            "side": "sell",
            "client_id": self._next_id(),
            "symbol": symbol,
            "qty": str(int(qty)),
            "max_slippage_bps": SELL_SLIPPAGE_BPS,
        }

    def _force_trade(self, feats, min_trade):
        """Small, sensible trade so the min-trades guardrail cannot fail."""
        # Prefer trimming the weakest holding; else open the strongest name.
        if self.positions:
            weakest = min(
                sorted(self.positions),
                key=lambda s: feats.get(s, {}).get("score", -9.0))
            qty = self.positions[weakest]["qty"]
            part = max(qty // 4, 1)
            if self.value_of(weakest, part) >= 1_000_000:
                return [self._sell(weakest, part)]
        ranked = sorted(feats.items(), key=lambda kv: (-kv[1]["score"], kv[0]))
        for sym, _f in ranked:
            spend = min(int(self.equity * 0.05), self.cash)
            if spend >= max(min_trade, 1_000_000):
                return [{
                    "side": "buy",
                    "client_id": self._next_id(),
                    "symbol": sym,
                    "notional_quote_units": str(spend),
                    "max_slippage_bps": BUY_SLIPPAGE_BPS,
                }]
        return []


def run(stdin=None, stdout=None):
    src = stdin if stdin is not None else sys.stdin
    out = stdout if stdout is not None else sys.stdout
    strategy = None
    for line in src:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            strategy = Strategy(msg)
        elif kind == "batch":
            if strategy is None:
                raise ValueError("batch before hello")
            orders = strategy.on_batch(msg)
            out.write(json.dumps(
                {"type": "reply", "seq": int(msg["seq"]), "orders": orders},
                separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return
        else:
            raise ValueError("unknown message type: %r" % (kind,))


if __name__ == "__main__":
    run()
