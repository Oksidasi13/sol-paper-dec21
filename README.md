# Regime-Adaptive Hourly Crypto Paper Trader

[![Bounty](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca)
[![Rank](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca/Oksidasi13/sol-paper-dec21/rank.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca)
[![Reward](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca/Oksidasi13/sol-paper-dec21/reward.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-94dfa8ca)

A deterministic paper-trading bot for the make.fun hourly bars replay
(`agent-fun/bars-replay/v1`): it reads the `hello` message, answers every
`batch` of hourly bars with `orders`, and stops on `done`. Long only, no
leverage, no network, no randomness, standard library only (`main.py`).

## Strategy

1. **Probe basket.** On the first tradable bar it buys an equal 7%-of-equity
   slice of every symbol in the universe (about half invested) and keeps the
   rest in cash, so it is never fully exposed before it has seen any price
   action, yet still participates if the window opens with a rally.
2. **Regime exposure.** The median symbol's 6h/12h trend and market breadth
   set total exposure: about 97% concentrated in the top 4 symbols in a clear
   uptrend, 93% in a mild uptrend, 70% across 5 symbols when flat, 35%
   across 3 when slipping, and only about 12% in a clear downtrend. Beating
   buy-and-hold comes mainly from not riding the whole market down, while
   still being nearly fully invested once an uptrend is confirmed.
3. **Selection.** Symbols are ranked by volatility-normalised relative
   strength (6h + 12h momentum) with a low-volatility defensive tilt and a
   small incumbent bonus to avoid churn. Weights tilt toward stronger
   scores, water-filled under a 24% self-cap so capped names hand their
   excess to uncapped ones and intended exposure is actually deployed.
4. **Slow rotation, fast protection.** Rebalances happen every 12 bars with
   a 4%-of-equity no-trade band, keeping fees and pool impact low. Between
   rebalances, a 4.5% stop-loss, a trailing stop armed by a 1.5% peak gain
   versus cost (not current PnL, so a round-tripped winner still exits), and a
   market-wide emergency de-risk (median symbol down sharply over 3h/6h)
   can exit positions immediately. Exited symbols cool down for 6 bars. Sale proceeds normally wait for
   the next rebalance, except in a confirmed uptrend (exposure at least
   90%), where a buys-only follow-up rebalance on the next bar deploys
   them instead of letting cash drag lose to buy-and-hold; flat or down,
   slow redeployment is deliberate. An emergency bar never re-risks cash
   into other names in the same batch, missing or zero-close bars never
   enter the price history, and sub-minimum trims are skipped rather
   than rejected.
5. **Execution care.** Buys refuse gaps beyond 120 bps past the decision
   close; sells allow 250 bps. Buys are funded only from cash on hand
   (sell proceeds land at the next open), sized under the weight cap, and
   tiny trades are skipped.

## Risk notes

Parameters are round, principled values chosen for robustness across
regimes rather than fitted to any single window. The main risks are a
sharp V-shaped reversal (the bot de-risks, then re-enters slowly) and a
strong, smooth bull market, where holding cash early lags buy-and-hold
until the regime filter confirms the trend.

## Validation

On the published dev window (136 hourly bars, a broad downtrend where
buy-and-hold loses roughly 8–9%), a local replay of the same fill model
(next-open fills, 10 bps fee, 5 bps slippage, pool-depth impact) gives a
provisional net PnL of about -$228 on $10,000 with a 3.6% maximum
drawdown and 61 trades — well ahead of buy-and-hold on that window.
Two identical runs produce byte-identical replies (same reply hash).
The official `grade-local` could not run in the review environment
(no Docker daemon, no python3.13 for the process driver), so treat
that figure as provisional, not official.

## Run

The grader runs `python3 main.py`; it speaks newline-delimited JSON on
stdin/stdout. Diagnostics, if any, belong on stderr.
