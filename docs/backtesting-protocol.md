# Strategy research and backtesting protocol

This protocol applies to every existing and future strategy in this repository. A strategy may not be called the project’s best candidate based only on its development-period result.

## Canonical chronological splits

The dates live in [`local_backtest/experiment_splits.json`](../local_backtest/experiment_splits.json) so experiments share one definition:

| Split | Dates | Allowed use |
|---|---|---|
| Development | 2020-01-01 to 2023-12-31 | Form hypotheses, compare candidates, and make limited changes |
| Selection | 2024-01-01 to 2024-12-31 | Choose among candidates after development is frozen |
| Final test | 2025-01-01 to 2026-12-31 | One final evaluation; do not tune against these results |

If a strategy or parameter is changed after inspecting the final test, that period is no longer an untouched test for that version. Record the change and use a new, later period for the next final evaluation. Do not move split dates silently; version the split configuration and explain why.

## Candidate comparison

1. State the strategy hypothesis and candidate parameters before running the comparison. Keep the parameter search small and economically motivated.
2. Compare candidates on the same instrument, exact candles, session calendar, contract-roll policy, warm-up rules, fees, slippage, and fill model. If a strategy uses different instruments (for example futures versus options), treat it as a separate experiment with its own matched dataset and costs.
3. Tune only on Development. Use Selection to choose a candidate; do not keep changing parameters until the Selection result looks best.
4. Evaluate the chosen, frozen configuration once on Final test. Report net returns after costs, drawdown, expectancy, trade count, and stability across years/market conditions. A high total return or win rate alone is not a selection rule.
5. Preserve every run manifest, including negative results. Record the data hash, strategy source hash, configuration, assumptions, date splits, and metrics.

## Historical data and cache

- Use Groww's Backtesting API for the current NIFTY F&O research source. Download dated contracts; do not treat a single expiring futures contract as a multi-year series.
- Store normalized downloads under `data/historical/`. Verified Groww request chunks are cached under `data/historical/.cache/groww/`, keyed by symbol and stable 28-day windows. Strategy runs reuse these local chunks, including when running without an API token if all requested dates are cached; when the range grows, only uncovered dates are fetched and appended to the existing final chunk.
- Cache files are persistent research inputs. Do not delete or silently refresh them. Use `--refresh-data` only when deliberately asking Groww to re-fetch the requested range; record the resulting data hash because a refreshed dataset may differ.
- Keep the raw contract identity and source metadata. Build any continuous futures series with a written roll rule; apply that same rule across all candidates. Do not use an adjusted continuous price series as if it were the executable contract price for P&L.
- Check timestamps, duplicate/missing bars, session boundaries, OHLC validity, volume, and open interest before a run. Cache presence does not prove data completeness.

## Paper promotion

Promote a candidate only after it passes the frozen Final test and its exact strategy source/configuration and execution assumptions are represented by the paper preflight report. Start PAPER with the same selected strategy and matching report. The current project’s mock feed is synthetic, so a useful forward paper trial also requires a real market-data feed connected to the paper broker; paper results on the mock feed validate application behavior, not market performance.
