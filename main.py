#!/usr/bin/env python3
"""Hourly SOL/USDC paper-trading bot (agent-fun/bars-replay/v1).

Strategy in one paragraph: start with a diversified probe basket, then let
the market regime decide how much capital is at risk.  Every 12 bars (plus a next-bar, buys-only follow-up that
deploys sale proceeds) the bot re-ranks the universe by volatility-normalised relative strength with a
defensive (low-volatility) tilt, concentrates into the leaders when the
median symbol is trending up, and retreats toward cash when it is trending
down.  Between rebalances, hard stops, a trailing stop and a market-wide
emergency de-risk rule protect capital.  A wide no-trade band and a slow
rebalance clock keep turnover (fees + pool impact) low.  Everything is
deterministic: no clock, no randomness, no environment, no network.
"""

import json
import math
import statistics
import sys

# --- Tunable constants (round, principled values; not fitted to one window) ---
INIT_WEIGHT = 0.07        # per-symbol probe weight on the first tradable bar
REBALANCE_EVERY = 12      # bars between portfolio rebalances
EARLY_CHECK_BARS = (2, 3)  # first regime checks, soon after the probe fills
BAND = 0.04               # ignore target-weight changes smaller than 4% of equity
MIN_TRADE_FRACTION = 0.012  # ignore trades under 1.2% of equity
MAX_WEIGHT = 0.24         # stay just under the 25% harness cap
STOP_LOSS = -0.045        # exit a position down 4.5% from cost
TRAIL_ARM = 0.015         # trailing stop arms once up 1.5%
TRAIL_GIVEBACK = -0.04    # ... and exits on a 4% fall from the peak close
EMERGENCY_3H = -0.018     # median symbol down 1.8% in 3h ...
EMERGENCY_6H = -0.035     # ... or 3.5% in 6h: de-risk now
COOLDOWN_BARS = 6         # no re-entry for 6 bars after a full exit
BUY_SLIPPAGE_BPS = 120    # refuse to chase a gap up
SELL_SLIPPAGE_BPS = 250   # exits get more room, but not a liquidity void


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = hello.get("warmup_bars", 0)
        self.max_orders = hello["caps"]["max_orders_per_bar"]
        self.max_weight_bps = hello["caps"]["max_weight_bps"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.history = {s: [] for s in self.symbols}   # closes, oldest first
        self.latest = {}                               # symbol -> last bar
        self.positions = {}                            # symbol -> (qty, cost)
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.peak_close = {}                           # symbol -> peak close held
        self.cooldown_until = {}
        self.order_seq = 0
        self.filled_trades = 0
        self.started = False
        self.last_emergency = -100
        self.followup = False   # deploy sale proceeds on the next bar
        self.emergency_now = False

    # -- account helpers -----------------------------------------------------
    def value_units(self, symbol, qty):
        """Position value in quote units at the latest close."""
        bar = self.latest.get(symbol)
        if bar is None or qty == 0:
            return 0
        meta = self.meta[symbol]
        return (qty * int(bar["c"]) * 10 ** self.quote_scale
                // 10 ** (meta["qty_scale"] + meta["price_scale"]))

    def weight(self, symbol):
        held = self.positions.get(symbol)
        if held is None or self.equity <= 0:
            return 0.0
        return self.value_units(symbol, held[0]) / self.equity

    def order(self, side, symbol, amount):
        self.order_seq += 1
        key = "notional_quote_units" if side == "buy" else "qty"
        return {
            "side": side,
            "client_id": "o%d" % self.order_seq,
            "symbol": symbol,
            key: str(int(amount)),
            "max_slippage_bps": BUY_SLIPPAGE_BPS if side == "buy" else SELL_SLIPPAGE_BPS,
        }

    # -- indicator helpers ---------------------------------------------------
    def ret(self, symbol, hours):
        closes = self.history[symbol]
        if len(closes) < 2 or closes[-1] <= 0:
            return 0.0
        actual = min(hours, len(closes) - 1)
        if closes[-1 - actual] <= 0:
            return 0.0
        # Short history: use what exists at face value.  Shrinking it would
        # also shrink the emergency de-risk signal exactly when a crash
        # starts in the first bars.
        return closes[-1] / closes[-1 - actual] - 1.0

    def volatility(self, symbol):
        closes = self.history[symbol][-13:]
        if len(closes) < 4:
            return 0.008
        rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes)) if closes[i] > 0 and closes[i - 1] > 0]
        return max(statistics.pstdev(rets), 0.002) if len(rets) >= 3 else 0.008

    def median_ret(self, hours):
        return statistics.median(self.ret(s, hours) for s in self.symbols)

    # -- main decision -------------------------------------------------------
    def on_batch(self, batch):
        seq = batch["seq"]
        seen = {}
        for bar in batch["bars"]:
            if bar["symbol"] in self.history and int(bar["c"]) > 0:
                seen[bar["symbol"]] = bar
        for symbol, bar in seen.items():
            self.latest[symbol] = bar
            # Only bars actually present enter history: appending the stale
            # latest close for a missing symbol would fabricate flat returns
            # and dilute every momentum/volatility estimate.
            self.history[symbol].append(float(bar["c"]))
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in account["positions"]
        }
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled_trades += 1
        for symbol in list(self.peak_close):
            if symbol not in self.positions:
                del self.peak_close[symbol]
        for symbol in self.positions:
            close = float(self.latest[symbol]["c"]) if symbol in self.latest else 0.0
            self.peak_close[symbol] = max(self.peak_close.get(symbol, close), close)

        if seq < self.warmup:
            return []
        tradable_bar = seq - self.warmup

        if not self.started:
            self.started = True
            if max(len(h) for h in self.history.values()) <= 12:
                return self.probe_basket()
            # A long warm-up already gave us history: go straight to targets.
            return self.rebalance(tradable_bar, [])

        orders, exited = self.risk_exits(tradable_bar)
        scheduled = tradable_bar in EARLY_CHECK_BARS or (
            tradable_bar >= REBALANCE_EVERY and tradable_bar % REBALANCE_EVERY == 0
        )
        if scheduled or self.followup:
            # A follow-up rebalance deploys yesterday's sale proceeds (they
            # only land at the next open); without it rotated capital would
            # sit in cash until the next 12-bar rebalance.  The no-trade
            # band keeps the follow-up from churning.
            self.followup = False
            before = len(orders)
            orders = self.rebalance(tradable_bar, orders, exited, buys_only=not scheduled)
            if (
                scheduled
                and self.regime()[0] >= 0.90
                and any(o["side"] == "sell" for o in orders[before:])
            ):
                # Only in a confirmed uptrend: there cash drag loses to
                # buy-and-hold.  Flat/down, slow redeployment is a feature.
                self.followup = True
        elif tradable_bar >= 48 and tradable_bar % 6 == 0 and self.filled_trades < 8:
            # Guardrail insurance: the probe basket normally fills 7 buys and
            # the first rebalance adds more, but if fills were rejected we
            # still need the minimum trade count before the window ends.
            orders = self.guardrail_probes()
        return orders[: self.max_orders]

    def guardrail_probes(self):
        """Small buys in the calmest symbols, only to reach the trade minimum."""
        calmest = sorted(self.symbols, key=lambda s: (self.volatility(s), s))
        orders = []
        amount = max(self.min_notional, int(self.equity * 0.02))
        for symbol in calmest:
            if len(orders) + self.filled_trades >= 9:
                break
            room = self.max_weight_bps * self.equity // 10000 - self.value_units(
                symbol, self.positions.get(symbol, (0, 0))[0]
            )
            if symbol in self.latest and amount <= min(self.cash, room):
                orders.append(self.order("buy", symbol, amount))
        return orders

    def probe_basket(self):
        """First tradable bar: equal probe across the universe, cash in reserve."""
        orders = []
        budget = min(self.cash, int(self.equity * INIT_WEIGHT * len(self.symbols)))
        each = budget // max(1, len(self.symbols))
        cap = self.max_weight_bps * self.equity // 10000
        each = min(each, cap)
        if each < self.min_notional:
            return []
        for symbol in self.symbols:
            if symbol in self.latest:
                orders.append(self.order("buy", symbol, each))
        return orders[: self.max_orders]

    def risk_exits(self, bar_index):
        orders, exited = [], set()
        emergency = (
            self.median_ret(3) < EMERGENCY_3H or self.median_ret(6) < EMERGENCY_6H
        ) and bar_index - self.last_emergency >= COOLDOWN_BARS
        for symbol, (qty, cost) in sorted(self.positions.items()):
            if cost <= 0 or symbol not in self.latest:
                continue
            pnl = self.value_units(symbol, qty) / cost - 1.0
            close = float(self.latest[symbol]["c"])
            peak = self.peak_close.get(symbol, close)
            trail = close / peak - 1.0 if peak > 0 else 0.0
            # Arm on the peak gain versus cost, not current pnl: a position
            # that was up 10% and fell back to +1% must still trail-exit.
            peak_pnl = (1.0 + pnl) * peak / close - 1.0 if close > 0 else pnl
            if (
                pnl < STOP_LOSS
                or (peak_pnl > TRAIL_ARM and trail < TRAIL_GIVEBACK)
                or (emergency and pnl < -0.01)
            ):
                orders.append(self.order("sell", symbol, qty))
                exited.add(symbol)
                self.cooldown_until[symbol] = bar_index + COOLDOWN_BARS
        self.emergency_now = emergency
        if emergency:
            self.last_emergency = bar_index
            if not orders:
                # Nothing individually broken, but the market is falling fast:
                # halve every position rather than ride it down fully invested.
                for symbol, (qty, _cost) in sorted(self.positions.items()):
                    if qty // 2 > 0:
                        orders.append(self.order("sell", symbol, qty // 2))
                    exited.add(symbol)
        return orders, exited

    def regime(self):
        """(target exposure, how many symbols to hold) from the median symbol."""
        med6 = self.median_ret(6)
        med12 = self.median_ret(12)
        trend = 0.5 * med6 + 0.5 * med12 if len(self.history[self.symbols[0]]) > 12 else med6
        breadth = sum(1 for s in self.symbols if self.ret(s, 6) > 0) / len(self.symbols)
        if trend > 0.008 and breadth >= 0.57:
            return 0.97, 4
        if trend > 0.002:
            return 0.93, 4
        if trend > -0.004:
            return 0.70, 5
        if trend > -0.012:
            return 0.35, 3
        return 0.12, 2

    def scores(self, bar_index, strong_up):
        vols = {s: self.volatility(s) for s in self.symbols}
        vol_median = statistics.median(vols.values())
        result = {}
        for symbol in self.symbols:
            momentum = (0.5 * self.ret(symbol, 6) + 0.5 * self.ret(symbol, 12)) / (
                vols[symbol] * 3.0
            )
            defensive = -(vols[symbol] / vol_median - 1.0)
            score = momentum + 0.5 * defensive
            if symbol in self.positions:
                score += 0.15  # incumbent bonus: avoid churn for tiny edges
            if self.cooldown_until.get(symbol, -1) > bar_index and not strong_up:
                score -= 10.0
            result[symbol] = score
        return result

    def rebalance(self, bar_index, orders, exited=frozenset(), buys_only=False):
        exposure, slots = self.regime()
        strong_up = exposure >= 0.95
        scores = self.scores(bar_index, strong_up)
        ranked = sorted(self.symbols, key=lambda s: (-scores[s], s))
        chosen = ranked[:slots]
        if exposure <= 0.30:
            chosen = [s for s in chosen if scores[s] > -0.6] or ranked[:1]
        raw = {s: max(0.4, 1.0 + 0.3 * max(-1.5, min(2.0, scores[s]))) for s in chosen}
        # Water-fill: capped names (24% self-cap; 4 slots cannot reach 97%
        # exposure if the tilt is simply clipped) hand their excess to the
        # uncapped chosen names so intended exposure is actually deployed.
        target = {s: 0.0 for s in chosen}
        remaining, pool = exposure, list(chosen)
        while pool and remaining > 1e-9:
            total = sum(raw[s] for s in pool)
            capped = [s for s in pool if remaining * raw[s] / total >= MAX_WEIGHT]
            if not capped:
                for s in pool:
                    target[s] = remaining * raw[s] / total
                break
            for s in capped:
                target[s] = MAX_WEIGHT
                remaining -= MAX_WEIGHT
                pool.remove(s)

        # Sells / trims first; their proceeds only land at the next open, so
        # buys below are funded from cash already on hand.
        for symbol in sorted(self.positions):
            if symbol in exited or buys_only:
                # buys_only (follow-up): deploy proceeds, never re-rotate
                # one bar after the scheduled rebalance.
                continue
            qty = self.positions[symbol][0]
            current = self.weight(symbol)
            goal = target.get(symbol, 0.0)
            if goal == 0.0:
                orders.append(self.order("sell", symbol, qty))
                self.cooldown_until[symbol] = bar_index + COOLDOWN_BARS
            elif current - goal > BAND:
                fraction = (current - goal) / current
                trim_qty = int(qty * fraction)
                # A trim under the harness minimum notional only earns a
                # rejection; leave the small overweight alone.
                if trim_qty > 0 and self.value_units(symbol, trim_qty) >= self.min_notional:
                    orders.append(self.order("sell", symbol, trim_qty))

        if self.emergency_now:
            # De-risking bar: do not re-risk sale proceeds / spare cash into
            # other names in the same batch.
            return orders[: self.max_orders]
        cash_available = self.cash
        min_trade = max(self.min_notional, int(self.equity * MIN_TRADE_FRACTION))
        for symbol in chosen:
            if symbol in exited or symbol not in self.latest:
                continue
            gap = target[symbol] - self.weight(symbol)
            if gap <= BAND:
                continue
            amount = min(int(gap * self.equity), int(cash_available * 0.99))
            room = self.max_weight_bps * self.equity // 10000 - self.value_units(
                symbol, self.positions.get(symbol, (0, 0))[0]
            )
            amount = min(amount, room)
            if amount >= min_trade:
                orders.append(self.order("buy", symbol, amount))
                cash_available -= amount
        return orders[: self.max_orders]


def main():
    bot = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        kind = message.get("type")
        if kind == "hello":
            bot = Bot(message)
        elif kind == "batch" and bot is not None:
            reply = {"type": "reply", "seq": message["seq"], "orders": bot.on_batch(message)}
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
