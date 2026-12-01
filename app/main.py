from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import time
from collections import defaultdict, deque
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from starlette.middleware.sessions import SessionMiddleware
from nicegui import app, ui

from .engine import STRATEGY_FACTORIES, TradingEngine

load_dotenv()

IST = ZoneInfo("Asia/Kolkata")
PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKTEST_REPORTS = Path(os.getenv("BACKTEST_REPORT_DIR", str(PROJECT_ROOT / "reports"))).expanduser().resolve()
STRATEGY_SOURCE = PROJECT_ROOT / "strategies" / "nifty_orb.py"
MAX_REPORT_BYTES = 1_000_000


def _secret(name: str) -> str:
    value = os.getenv(name, "").strip()
    lowered = value.lower()
    if not value or lowered in {"change-me", "changeme", "password", "secret"} or any(
        marker in lowered for marker in ("replace-with", "your-secret", "your-password", "example")
    ):
        raise RuntimeError(f"{name} must be configured with a non-default value")
    minimum = 32 if name == "SESSION_SECRET" else 12
    if len(value) < minimum:
        raise RuntimeError(f"{name} must contain at least {minimum} characters")
    return value


APP_PASSWORD = _secret("APP_PASSWORD")
SESSION_SECRET = _secret("SESSION_SECRET")
app.add_middleware(SessionMiddleware, secret_key=SESSION_SECRET, same_site="lax",
                   https_only=os.getenv("COOKIE_SECURE", "false").lower() == "true")
engine = TradingEngine()
_attempts: dict[str, deque[float]] = defaultdict(deque)


@app.on_startup
async def startup() -> None:
    await engine.start()


@app.on_shutdown
async def shutdown() -> None:
    await engine.stop()


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "mode": engine.mode}


def _format_inr(value: float) -> str:
    sign = "−" if value < 0 else ""
    integer, fraction = f"{abs(value):.2f}".split(".")
    if len(integer) > 3:
        prefix = integer[:-3]
        first = len(prefix) % 2 or 2
        grouped = prefix[:first] + "".join("," + prefix[index:index + 2] for index in range(first, len(prefix), 2))
        integer = grouped + "," + integer[-3:]
    return f"{sign}₹{integer}.{fraction}"


def _format_ist(value: object) -> str:
    if not value:
        return "—"
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(IST).strftime("%d %b %Y, %I:%M %p IST")
    except (TypeError, ValueError):
        return "—"


def _load_latest_backtest(strategy_id: str | None = None) -> tuple[Path | None, dict | None]:
    if not BACKTEST_REPORTS.is_dir():
        return None, None
    try:
        candidates = sorted(
            (path for path in BACKTEST_REPORTS.glob("*.json") if path.is_file() and not path.is_symlink()),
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


def _same_number(actual: object, expected: float) -> bool:
    try:
        return math.isclose(float(actual), float(expected), rel_tol=0.0, abs_tol=1e-9)
    except (TypeError, ValueError):
        return False


def _safe_float(value: object, default: float | None = None) -> float | None:
    try:
        number = float(value)
        return number if math.isfinite(number) else default
    except (TypeError, ValueError):
        return default


def metric(title: str, initial: str, detail: str = ""):
    with ui.card().classes("min-w-0 bg-slate-900 border border-slate-800 text-slate-100"):
        ui.html(title, tag="h2").classes("text-sm font-medium text-slate-400")
        value = ui.label(initial).classes("text-2xl font-bold tabular-nums")
        note = ui.label(detail).classes("text-xs text-slate-400")
    return value, note


@ui.page("/")
async def index() -> None:
    ui.dark_mode().enable()
    ui.colors(primary="#2563eb", secondary="#0f172a", accent="#14b8a6")
    ui.query("html").style("color-scheme: dark")
    ui.query("body").classes("bg-slate-950 text-slate-100")

    ui.html("Skip to main content", tag="a").props('href="#main-content"').classes(
        "sr-only focus:not-sr-only focus:fixed focus:left-4 focus:top-4 focus:z-50 "
        "focus:rounded focus:bg-slate-100 focus:px-4 focus:py-2 focus:text-slate-900"
    )

    if not app.storage.user.get("authenticated"):
        with ui.element("main").props('id="main-content" tabindex="-1"').classes("absolute-center w-full max-w-sm scroll-mt-4 p-4"):
            with ui.column().classes("w-full p-8 rounded-xl shadow-lg bg-slate-900 border border-slate-700 text-slate-100"):
                ui.html("Algo Trader", tag="h1").classes("text-2xl font-bold")
                ui.label("Paper-first strategy execution console").classes("text-slate-400")
                password = ui.input("Application password", password=True, password_toggle_button=True).props(
                    'autocomplete="current-password" name="app-password"'
                ).classes("w-full")
                error = ui.label("").props("role=alert aria-live=polite").classes("text-red-400")

                async def login() -> None:
                    request = ui.context.client.request
                    key = request.client.host if request.client else "unknown"
                    now = time.monotonic()
                    queue = _attempts[key]
                    while queue and now - queue[0] > 60:
                        queue.popleft()
                    if len(queue) >= 5:
                        error.text = "Too many attempts. Wait one minute."
                        return
                    queue.append(now)
                    if not hmac.compare_digest(str(password.value or ""), APP_PASSWORD):
                        error.text = "Incorrect password"
                        return
                    app.storage.user["authenticated"] = True
                    ui.navigate.to("/")

                ui.button("Sign in", on_click=login).classes("w-full")
        return

    with ui.header().classes("flex-wrap items-center justify-between gap-3 bg-slate-950 text-white"):
        ui.label("ALGO TRADER").classes("font-bold tracking-widest")
        with ui.row().classes("flex-wrap items-center gap-2"):
            connection = ui.badge("SYNTHETIC DATA · CHECKING", color="amber").props(
                "role=status aria-live=polite"
            )
            ui.button(
                "Broker token unavailable",
                icon="key",
                on_click=lambda: ui.notify(
                    "Broker authentication is unavailable until a broker adapter is configured.", type="warning"
                ),
            ).props("outline disable")
            ui.button("KILL SWITCH", color="red", icon="warning", on_click=lambda: kill_dialog.open()).classes("font-bold")

    with ui.element("main").props('id="main-content" tabindex="-1"').classes("w-full scroll-mt-4 space-y-4 pb-6"):
        ui.html("Trading dashboard", tag="h1").classes("px-4 pt-4 text-2xl font-bold")
        with ui.element("section").props('aria-label="Trading controls"').classes(
            "grid w-full grid-cols-1 gap-3 border-b border-slate-800 bg-slate-900 p-4 shadow-sm "
            "sm:grid-cols-2 xl:grid-cols-4"
        ):
            mode = ui.select(["OFF", "PAPER"], value=engine.mode, label="Execution mode").props("outlined name=execution-mode")
            strategy = ui.select({
                "none": "No strategy",
                "nifty-orb-base": "NIFTY ORB Base",
                "nifty-orb-extra-filters": "NIFTY ORB Extra Filters",
            }, value=engine.strategy_id, label="Strategy").props('outlined name="strategy" autocomplete="off"')
            capital = ui.number("Virtual capital (₹)", value=engine.config["capital"], min=1000, step=10000).props(
                'outlined name="virtual-capital" autocomplete="off" inputmode="decimal"'
            )
            risk = ui.number("Risk per trade (%)", value=engine.config["risk_pct"], min=0.01, max=5, step=0.05).props(
                'outlined name="risk-per-trade" autocomplete="off" inputmode="decimal"'
            )
            daily = ui.number("Max daily loss (₹)", value=engine.config["max_daily_loss"], min=1, step=100).props(
                'outlined name="max-daily-loss" autocomplete="off" inputmode="decimal"'
            )
            ui.label("LIVE unavailable until a broker adapter is configured").classes("self-center text-amber-300")
            strategy_status = ui.label(
                "Select a strategy before PAPER" if engine.strategy is None else f"Selected: {engine.strategy_id}"
            ).classes("self-center text-amber-300")
            control_error = ui.label("").props("role=alert aria-live=polite").classes("col-span-full min-w-0 break-words text-red-400")
            risk_policy = ui.label("").classes("col-span-full text-xs text-slate-400")
            ui.button("Sign out", on_click=lambda: logout()).props("flat")

        with ui.element("section").props('aria-label="Market data status"').classes("px-4"):
            market_status = ui.label("Waiting for simulated market data…").classes("text-sm text-slate-400")

        with ui.element("section").props('aria-label="Latest backtest review"').classes("px-4"):
            with ui.card().classes("w-full bg-slate-900 border border-slate-800 text-slate-100"):
                with ui.row().classes("w-full flex-wrap items-center justify-between gap-2"):
                    ui.html("Latest backtest", tag="h2").classes("text-lg font-semibold")
                    report_status = ui.badge("Checking report…", color="blue-grey").props("role=status aria-live=polite")
                    ui.button("Refresh report", icon="refresh", on_click=lambda: refresh_backtest_report()).props("outline dense")
                report_summary = ui.label("").classes("text-sm text-slate-200")
                report_details = ui.label("").classes("whitespace-pre-wrap break-all text-xs text-slate-400")
                report_guidance = ui.label("").classes("text-xs text-slate-400")

        with ui.element("section").props('aria-label="Paper trading metrics"').classes(
            "grid grid-cols-1 gap-4 px-4 sm:grid-cols-2 xl:grid-cols-4"
        ):
            pnl_card, pnl_detail = metric("Today's P&L", "₹0.00", "Realized and unrealized")
            balance_card, balance_detail = metric("Paper cash", "₹0.00", "Open P&L shown separately")
            position_card, position_detail = metric("Active position", "Flat", "No open paper position")
            win_card, win_detail = metric("Win rate today", "0.0%", "No closed trades today")

        with ui.element("section").props('aria-label="Executed trades"').classes("px-4"):
            ui.html("Executed trades", tag="h2").classes("mb-2 text-xl font-semibold")
            with ui.element("div").classes("w-full overflow-x-auto rounded-lg border border-slate-800"):
                table = ui.table(
                    columns=[
                        {"name": "created_at", "label": "Time (IST)", "field": "created_at", "sortable": True},
                        {"name": "mode", "label": "Mode", "field": "mode", "sortable": True},
                        {"name": "symbol", "label": "Symbol", "field": "symbol", "sortable": True},
                        {"name": "side", "label": "Side", "field": "side", "sortable": True},
                        {"name": "entry_price", "label": "Entry", "field": "entry_price", "sortable": True},
                        {"name": "exit_price", "label": "Exit", "field": "exit_price", "sortable": True},
                        {"name": "pnl", "label": "P&L", "field": "pnl", "sortable": True},
                    ],
                    rows=[],
                    row_key="id",
                    pagination=25,
                ).props('no-data-label="No paper trades yet"').classes("min-w-[900px] w-full tabular-nums")
                table.add_slot("body-cell-created_at", r"""
                    <q-td :props="props" class="tabular-nums">
                        {{ props.value ? new Intl.DateTimeFormat('en-IN', {dateStyle: 'medium', timeStyle: 'short', timeZone: 'Asia/Kolkata'}).format(new Date(props.value)) : '—' }}
                    </q-td>
                """)
                for field in ("entry_price", "exit_price"):
                    empty_value = "props.value === null" if field == "exit_price" else "false"
                    table.add_slot(f"body-cell-{field}", f"""
                        <q-td :props="props" class="tabular-nums text-right">
                            {{{{ {empty_value} ? '—' : new Intl.NumberFormat('en-IN', {{style: 'currency', currency: 'INR', maximumFractionDigits: 2}}).format(Number(props.value)) }}}}
                        </q-td>
                    """)
                table.add_slot("body-cell-pnl", r"""
                    <q-td :props="props" class="tabular-nums text-right">
                        <span :class="Number(props.value) >= 0 ? 'text-emerald-400' : 'text-rose-400'">
                            {{ new Intl.NumberFormat('en-IN', {style: 'currency', currency: 'INR', maximumFractionDigits: 2}).format(Number(props.value || 0)) }}
                        </span>
                    </q-td>
                """)

        with ui.expansion("System activity", icon="receipt_long", value=False).classes("mx-4"):
            ui.label("Routine HOLD events are hidden; trades and warnings remain visible.").classes("mb-2 text-xs text-slate-400")
            logs = ui.log(max_lines=100).props('role="log" aria-label="System activity log" aria-live="polite"').classes(
                "h-48 w-full bg-slate-950 text-green-300"
            )

    with ui.dialog() as paper_dialog, ui.card().classes("w-full max-w-lg bg-slate-900 text-slate-100"):
        ui.html("Start PAPER mode?", tag="h2").classes("text-lg font-semibold")
        ui.label("This starts the synthetic feed and allows paper orders. LIVE trading is unavailable.").classes("text-sm text-slate-300")
        paper_confirm_summary = ui.label("").classes("text-sm text-slate-200")
        ui.label("A matching backtest report confirms strategy and settings provenance, not future performance.").classes("text-xs text-slate-400")
        with ui.row().classes("justify-end"):
            ui.button("Cancel", on_click=paper_dialog.close).props("flat")
            ui.button("Start PAPER", color="primary", on_click=lambda: confirm_paper())

    with ui.dialog() as kill_dialog, ui.card().classes("w-full max-w-lg bg-slate-900 text-slate-100"):
        ui.html("Flatten paper position and turn OFF?", tag="h2").classes("text-lg font-semibold")
        ui.label("This closes any open paper position and latches the engine OFF.").classes("text-sm text-slate-300")
        with ui.row().classes("justify-end"):
            ui.button("Cancel", on_click=kill_dialog.close).props("flat")
            ui.button("Confirm KILL SWITCH", color="red", on_click=lambda: confirm_kill())

    report_state: dict[str, Path | dict | None] = {"path": None, "manifest": None}
    refresh_error_state = {"message": None}
    last_trade_signature: tuple = ()
    last_event_id = 0
    last_capital = float(engine.config["capital"])

    def report_issues(manifest: dict | None) -> list[str]:
        if manifest is None:
            return ["No valid local backtest report found in ./reports"]
        issues = []
        if engine.strategy is None:
            issues.append("select a strategy")
        elif manifest.get("strategy_id") != engine.strategy_id:
            issues.append("strategy differs from the report")
        try:
            current_hash = hashlib.sha256(STRATEGY_SOURCE.read_bytes()).hexdigest()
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
        issues.extend(f"{name} differs from the report" for actual, expected, name in expected_settings
                      if not _same_number(actual, expected))
        return issues

    def render_backtest_report() -> None:
        manifest = report_state["manifest"]
        path = report_state["path"]
        if not isinstance(manifest, dict) or not isinstance(path, Path):
            report_status.text = "No valid report found"
            report_status.props("color=amber")
            report_summary.text = "Save a local run manifest under ./reports to compare it with the selected PAPER settings."
            report_details.text = "Command: python local_backtest/run_backtest.py --strategy orb-base --data .\\candles.parquet --execution-mode FUTURES --report .\\reports\\orb-run.json"
            report_guidance.text = "PAPER stays OFF until a report matches the selected strategy, current source and simulation settings."
            paper_confirm_summary.text = "No matching report is available."
            return

        issues = report_issues(manifest)
        report_status.text = "Settings match" if not issues else "Review required"
        report_status.props(f"color={'green' if not issues else 'amber'}")
        data = manifest.get("data", {})
        metrics = manifest.get("metrics", {})
        execution = manifest.get("execution", {})
        date_range = f"{_format_ist(data.get('start'))} → {_format_ist(data.get('end'))}"
        net_pnl = _safe_float(metrics.get("net_pnl"), 0.0) or 0.0
        sharpe = _safe_float(metrics.get("sharpe_ratio"))
        drawdown = _safe_float(metrics.get("max_drawdown_pct"), 0.0) or 0.0
        win_rate = _safe_float(metrics.get("win_rate_pct"), 0.0) or 0.0
        rows = max(0, int(_safe_float(data.get("rows"), 0.0) or 0))
        fee = _safe_float(execution.get("fee_per_order"), 0.0) or 0.0
        sharpe_text = f"{sharpe:.2f}" if sharpe is not None else "n/a"
        report_summary.text = (
            f"{manifest['strategy_id']} · {execution.get('mode', 'unknown')} · {date_range} · "
            f"{rows:,} candles · Net P&L {_format_inr(net_pnl)} · Sharpe {sharpe_text}"
        )
        report_details.text = (
            f"Report: {path.name} · created {_format_ist(manifest.get('created_at_utc'))}\n"
            f"Max drawdown: {drawdown:.2f}% · Win rate: {win_rate:.2f}%\n"
            f"Fill model: {execution.get('fill_model', 'unknown')} · Slippage: {execution.get('slippage_ticks', '—')} ticks · "
            f"Fee: {_format_inr(fee)} per order\n"
            f"Data SHA-256: {data.get('sha256', 'unavailable')}\n"
            f"Strategy source SHA-256: {manifest.get('strategy_source_sha256', 'unavailable')}"
        )
        if issues:
            report_guidance.text = "PAPER is blocked: " + "; ".join(issues) + ". Refresh this report after changing the backtest or paper settings."
            paper_confirm_summary.text = "PAPER cannot start until the report matches."
        else:
            report_guidance.text = (
                "Matching settings confirm run provenance, not future performance. Review the date range, drawdown, "
                "costs and data quality. Backtests fill at the next bar open with spread-based slippage; "
                "PAPER fills at the next mock tick with a fixed tick offset."
            )
            paper_confirm_summary.text = (
                f"{manifest['strategy_id']} · {execution.get('mode')} · source and current settings match. "
                "Backtest and paper fill models differ."
            )

    def refresh_backtest_report() -> None:
        path, manifest = _load_latest_backtest(engine.strategy_id if engine.strategy is not None else None)
        report_state["path"] = path
        report_state["manifest"] = manifest
        render_backtest_report()

    async def change_mode(event) -> None:
        if event.value == "PAPER":
            mode.value = engine.mode
            issues = report_issues(report_state["manifest"])
            if issues:
                control_error.text = "PAPER not started: " + "; ".join(issues) + "."
                return
            control_error.text = ""
            render_backtest_report()
            paper_dialog.open()
            return
        try:
            await engine.set_mode(event.value)
            control_error.text = ""
        except Exception as exc:
            mode.value = engine.mode
            control_error.text = str(exc)

    async def confirm_paper() -> None:
        paper_dialog.close()
        issues = report_issues(report_state["manifest"])
        if issues:
            control_error.text = "PAPER not started: " + "; ".join(issues) + "."
            return
        try:
            await engine.set_mode("PAPER")
            mode.value = engine.mode
            control_error.text = ""
            ui.notify("PAPER mode started on the synthetic feed.", type="positive")
        except Exception as exc:
            mode.value = engine.mode
            control_error.text = str(exc)

    async def change_strategy(event) -> None:
        try:
            await engine.select_strategy(str(event.value))
            strategy_status.text = (
                "Select a strategy before PAPER" if engine.strategy is None
                else f"Selected: {engine.strategy_id}"
            )
            control_error.text = ""
            refresh_backtest_report()
        except Exception as exc:
            strategy.value = engine.strategy_id
            control_error.text = str(exc)

    async def change_risk(_event=None) -> None:
        nonlocal last_capital
        try:
            requested_capital = float(capital.value)
            if abs(requested_capital - last_capital) > 0.01:
                await engine.set_capital(requested_capital)
                last_capital = requested_capital
            await engine.set_risk(risk_pct=float(risk.value), max_daily_loss=float(daily.value))
            risk_policy.text = (
                f"Daily loss lock: the lower of {_format_inr(float(engine.config['max_daily_loss']))} "
                f"or {engine.config['max_daily_loss_pct']:g}% of session capital."
            )
            control_error.text = ""
            render_backtest_report()
        except Exception as exc:
            control_error.text = str(exc)

    async def kill() -> None:
        try:
            closed = await engine.kill_switch()
            mode.value = "OFF"
            ui.notify(f"KILL SWITCH active. Flattened {len(closed)} paper position(s); mode is OFF.", type="negative")
        except Exception as exc:
            ui.notify(f"KILL SWITCH encountered an error; engine remains latched OFF: {exc}", type="negative")

    async def confirm_kill() -> None:
        kill_dialog.close()
        await kill()

    async def logout() -> None:
        app.storage.user.clear()
        ui.navigate.to("/")

    async def refresh() -> None:
        nonlocal last_trade_signature, last_event_id
        try:
            data = await engine.dashboard()
            if data["error"]:
                connection.text = "PAPER PAUSED · CHECK LOGS"
                connection.props("color=red")
            elif data["connection"] == "Mock Feed":
                connection.text = "SYNTHETIC DATA · CONNECTED"
                connection.props("color=amber")
            else:
                connection.text = "FEED DISCONNECTED"
                connection.props("color=red")

            if data["last_tick"]:
                market_status.text = (
                    f"Simulated market sample · {data['symbol']} · 1-minute candles · "
                    f"Last sample {_format_ist(data['last_tick'])} · {_format_inr(float(data['last_price']))}"
                )
            else:
                market_status.text = f"Synthetic feed · {data['symbol']} · waiting for the first market sample"

            strategy_status.text = (
                "Select a strategy before PAPER" if data["strategy"] == "none"
                else f"Selected: {data['strategy_label']}"
            )
            pnl_card.text = _format_inr(float(data["pnl"]))
            pnl_detail.text = (
                f"Realized {_format_inr(float(data['realized_pnl']))} · "
                f"Unrealized {_format_inr(float(data['unrealized_pnl']))}"
            )
            balance_card.text = _format_inr(float(data["balance"]))
            position = data["position"]
            if not position:
                position_card.text = "Flat"
                position_detail.text = "No open paper position"
            else:
                position_card.text = (
                    f"{position['side']} {int(position['quantity']):,} @ "
                    f"{_format_inr(float(position['entry_price']))}"
                )
                stop = position.get("stop_price")
                target = position.get("target_price")
                position_detail.text = (
                    f"Stop {_format_inr(float(stop)) if stop else '—'} · "
                    f"Target {_format_inr(float(target)) if target else '—'}"
                )
            win_card.text = f"{float(data['win_rate']):.1f}%"
            closed_count = int(data["closed_trades_today"])
            win_detail.text = f"{closed_count} closed trade{'s' if closed_count != 1 else ''} today"

            new_signature = tuple(
                (t["id"], t["status"], t["created_at"], t["exit_price"], t["pnl"])
                for t in data["trades"]
            )
            if new_signature != last_trade_signature:
                table.rows = data["trades"]
                table.update()
                last_trade_signature = new_signature

            for event in reversed(data["events"]):
                event_id = int(event["id"])
                if event_id <= last_event_id:
                    continue
                last_event_id = max(last_event_id, event_id)
                if not str(event["message"]).startswith("HOLD "):
                    logs.push(
                        f"{_format_ist(event['created_at'])} [{event['level']}] {event['message']}"
                    )
            refresh_error_state["message"] = None
        except Exception as exc:
            message = f"Dashboard refresh error: {type(exc).__name__}: {exc}"
            if message != refresh_error_state["message"]:
                logs.push(message)
                refresh_error_state["message"] = message

    mode.on_value_change(change_mode)
    strategy.on_value_change(change_strategy)
    risk.on_value_change(change_risk)
    daily.on_value_change(change_risk)
    capital.on_value_change(change_risk)

    risk_policy.text = (
        f"Daily loss lock: the lower of {_format_inr(float(engine.config['max_daily_loss']))} "
        f"or {engine.config['max_daily_loss_pct']:g}% of session capital."
    )
    refresh_backtest_report()
    ui.timer(1.0, refresh)
    await refresh()


if __name__ in {"__main__", "app.main"}:
    ui.run(title="Algo Trader", host=os.getenv("HOST", "0.0.0.0"), port=int(os.getenv("PORT", "8080")),
           storage_secret=SESSION_SECRET, reload=False, show=False, workers=1)
