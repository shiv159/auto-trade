# Strategy and backtest rules

When adding a strategy, changing its rules or parameters, or comparing candidates, read and follow [`docs/backtesting-protocol.md`](docs/backtesting-protocol.md).

- Use the shared chronological splits in `local_backtest/experiment_splits.json` for every strategy in the same experiment.
- Keep the final test period untouched during strategy development and selection. Do not tune on it and then report it as out-of-sample.
- Compare candidates on identical cached data, instrument contracts, fees, slippage, and fill assumptions.
- Record strategy/configuration hashes and the dataset hash in each report. Promote only on held-out robustness, not in-sample return.
- Never remove local historical data/cache as part of a strategy or backtest task. Re-download only with the explicit `--refresh-data` option.
