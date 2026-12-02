from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv
from starlette.middleware.sessions import SessionMiddleware
from nicegui import app, ui

from .engine import TradingEngine
from .ui.dashboard import register_dashboard

load_dotenv()

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKTEST_REPORTS = Path(os.getenv("BACKTEST_REPORT_DIR", str(PROJECT_ROOT / "reports"))).expanduser().resolve()
STRATEGY_SOURCE = PROJECT_ROOT / "strategies" / "nifty_orb.py"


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


@app.on_startup
async def startup() -> None:
    await engine.start()


@app.on_shutdown
async def shutdown() -> None:
    await engine.stop()


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "mode": engine.mode}


register_dashboard(ui, app, engine, APP_PASSWORD, BACKTEST_REPORTS, STRATEGY_SOURCE)


if __name__ in {"__main__", "app.main"}:
    ui.run(title="Algo Trader", host=os.getenv("HOST", "0.0.0.0"), port=int(os.getenv("PORT", "8080")),
           storage_secret=SESSION_SECRET, reload=False, show=False, workers=1)
