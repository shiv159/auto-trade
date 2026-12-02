from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from pathlib import Path

from .engine import STRATEGY_FACTORIES
from .formatting import same_number


MAX_REPORT_BYTES = 1_000_000


def load_latest_backtest(reports_dir: Path, strategy_id: str | None = None) -> tuple[Path | None, dict | None]:
    if not reports_dir.is_dir():
        return None, None
    try:
        candidates = sorted(
            (path for path in reports_dir.glob("*.json") if path.is_file() and not path.is_symlink()),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return None, None

    valid_reports = []
    for path in candidates[:25]:
        try:
            if path.stat().st_size > MAX_REPORT_BYTES:
                continue
            manifest = json.loads(path.read_text(encoding="utf-8"))
            if (not isinstance(manifest, dict) or manifest.get("schema_version") != 1 or
                    manifest.get("strategy_id") not in STRATEGY_FACTORIES or
                    any(not isinstance(manifest.get(key), dict)
                        for key in ("strategy_config", "metrics", "data", "execution", "risk", "account"))):
                continue
            valid_reports.append((path, manifest))
        except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
            continue
    if strategy_id:
        matching_strategy = [
            report for report in valid_reports
            if report[1].get("strategy_id") == strategy_id and report[1].get("execution", {}).get("mode") == "FUTURES"
        ]
        if matching_strategy:
            return matching_strategy[0]
    if valid_reports:
        return valid_reports[0]
    return None, None


def report_issues(manifest: dict | None, engine, strategy_source: Path) -> list[str]:
    if manifest is None:
        return ["No valid local backtest report found in ./reports"]
    issues = []
    if engine.strategy is None:
        issues.append("select a strategy")
    elif manifest.get("strategy_id") != engine.strategy_id:
        issues.append("strategy differs from the report")
    try:
        current_hash = hashlib.sha256(strategy_source.read_bytes()).hexdigest()
    except OSError:
        current_hash = None
    if not current_hash or manifest.get("strategy_source_sha256") != current_hash:
        issues.append("strategy source changed since the backtest")
    if engine.strategy is not None and manifest.get("strategy_config") != asdict(engine.strategy.config):
        issues.append("strategy parameters differ from the report")

    execution = manifest.get("execution", {})
    risk_settings = manifest.get("risk", {})
    account = manifest.get("account", {})
    if execution.get("mode") != "FUTURES":
        issues.append("OPTION_PROXY results do not match the underlying paper simulator")
    expected_settings = [
        (account.get("initial_capital"), engine.config["capital"], "virtual capital"),
        (risk_settings.get("risk_per_trade_pct"), engine.config["risk_pct"], "risk per trade"),
        (risk_settings.get("max_daily_loss"), engine.config["max_daily_loss"], "daily loss limit"),
        (risk_settings.get("max_daily_loss_pct"), engine.config["max_daily_loss_pct"], "daily loss percentage"),
        (execution.get("slippage_ticks"), engine.config["slippage_ticks"], "slippage ticks"),
        (execution.get("tick_size"), engine.config["tick_size"], "tick size"),
        (execution.get("fee_per_order"), engine.config["fee_per_order"], "fees"),
        (execution.get("point_value"), engine.config["point_value"], "point value"),
        (execution.get("margin_requirement"), engine.config["margin_requirement"], "margin requirement"),
    ]
    if engine.strategy is not None:
        expected_settings.append((execution.get("lot_size"), engine.strategy.config.lot_size, "lot size"))
    issues.extend(
        f"{name} differs from the report"
        for actual, expected, name in expected_settings
        if not same_number(actual, expected)
    )
    return issues
