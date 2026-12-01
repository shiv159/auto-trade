from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

from .base import Candle, Signal, StrategyContext, StrategyDecision


IST = ZoneInfo("Asia/Kolkata")


@dataclass(frozen=True, slots=True)
class OrbConfig:
    extra_filters: bool = False
    atr_length: int = 14
    rvol_length: int = 20
    rvol_min: float = 1.10
    rvol_min_balanced: float = 1.50
    displacement_close_atr: float = 0.15
    displacement_range_atr: float = 0.80
    displacement_body_ratio: float = 0.50
    require_vwap: bool = True
    require_rvol: bool = True
    fail_closed_no_volume: bool = True
    retest_buffer_atr: float = 0.20
    invalidation_buffer_atr: float = 0.20
    min_retest_separation: int = 2
    max_retest_bars: int = 35
    confirmation_window: int = 4
    rejection_wick: float = 0.35
    confirmation_body: float = 0.45
    stop_padding: float = 3.0
    min_stop: float = 5.0
    max_stop: float = 60.0
    reward_risk: float = 2.0
    max_trades_per_day: int = 1
    skip_tuesday: bool = False
    max_extension_enabled: bool = True
    max_extension_orb_multiple: float = 1.50
    min_extension: float = 30.0
    max_extension: float = 50.0
    use_prior_value_area: bool = False
    prior_va_mode: str = "Off"
    use_liquidity_guard: bool = False
    include_value_area_walls: bool = False
    liquidity_clear_r: float = 1.0
    use_orb_atr_gate: bool = False
    min_orb_atr: float = 0.15
    max_orb_atr: float = 0.75
    use_orb_poc_anchor: bool = False
    value_area_row_points: float = 2.0
    value_area_percent: float = 70.0
    option_delta: float = 0.55
    lot_size: int = 65
    sizing_mode: str = "Fixed Lots"
    fixed_lots: int = 1
    max_risk_inr: float = 3000.0
    max_lots: int = 5
    use_stepped_lock: bool = False
    step_one_trigger_r: float = 1.10
    step_one_lock_r: float = 0.40
    step_two_trigger_r: float = 1.55
    step_two_lock_r: float = 1.00
    lock_floor_points: float = 2.0
    use_breakeven_lock: bool = True
    breakeven_trigger_r: float = 1.20
    breakeven_lock_points: float = 2.0
    use_stagnation_exit: bool = True
    stagnation_bars: int = 15
    stagnation_min_r: float = 0.50


class NiftyOrbStrategy:
    """1-minute Python port of the supplied NIFTY ORB Pine strategies.

    The model trades the underlying candles. Option mode is a delta PnL proxy,
    not a simulation of option premiums, IV, expiry, or Greeks.
    """

    strategy_id = "nifty-orb"
    orb_start = time(9, 15)
    orb_end = time(9, 20)
    entry_end = time(11, 15)
    eod_start = time(15, 15)

    def __init__(self, config: OrbConfig | None = None) -> None:
        self.config = config or OrbConfig()
        self._date: date | None = None
        self._orb_high: float | None = None
        self._orb_low: float | None = None
        self._orb_close: float | None = None
        self._orb_poc: float | None = None
        self._orb_bars: list[Candle] = []
        self._day_bars: list[Candle] = []
        self._previous_day: list[Candle] = []
        self._previous_high: float | None = None
        self._previous_low: float | None = None
        self._previous_vah: float | None = None
        self._previous_val: float | None = None
        self._state = 0
        self._break_index: int | None = None
        self._touch_index: int | None = None
        self._retest_extreme: float | None = None
        self._bull_exhausted = False
        self._bear_exhausted = False
        self._trades_today = 0
        self._bars_seen = 0
        self._true_ranges: deque[float] = deque(maxlen=self.config.atr_length)
        self._atr: float | None = None
        self._daily_true_ranges: deque[float] = deque(maxlen=14)
        self._daily_atr: float | None = None
        self._orb_atr_ratio: float | None = None
        self._volumes: deque[float] = deque(maxlen=self.config.rvol_length)
        self._vwap_pv = 0.0
        self._vwap_volume = 0.0
        self._previous_close: float | None = None
        self._previous_bar_high: float | None = None
        self._previous_bar_low: float | None = None
        self._active_stop: float | None = None
        self._active_target: float | None = None
        self._entry_bar: int | None = None
        self._max_favorable = 0.0
        self._initial_risk: float | None = None
        self._lock_tier = 0
        self._was_in_position = False
        self._pending_entry = False

    @property
    def _extra(self) -> bool:
        return self.config.extra_filters

    def on_candle(self, candle: Candle, context: StrategyContext) -> StrategyDecision:
        cfg = self.config
        local = candle.timestamp.astimezone(IST)
        session_date, clock = local.date(), local.time().replace(tzinfo=None)
        if candle.timeframe not in {"1m", "1min"}:
            return StrategyDecision(Signal.HOLD, "Pine strategy requires 1-minute candles")
        if self._date != session_date:
            self._finish_day()
            self._reset_day(session_date)

        self._bars_seen += 1
        prior_bar_high, prior_bar_low = self._previous_bar_high, self._previous_bar_low
        self._update_indicators(candle)
        in_orb = self.orb_start <= clock < self.orb_end
        if in_orb:
            self._orb_high = candle.high if self._orb_high is None else max(self._orb_high, candle.high)
            self._orb_low = candle.low if self._orb_low is None else min(self._orb_low, candle.low)
            self._orb_close = candle.close
            self._orb_bars.append(candle)
        elif clock >= self.orb_end and self._orb_high is not None and self._orb_poc is None:
            self._orb_poc = self._profile(self._orb_bars)[0]

        if self._orb_high is not None and self._orb_low is not None and clock >= self.orb_end:
            if self._orb_poc is None:
                self._orb_poc = self._profile(self._orb_bars)[0]

        in_position = context.position_side in {"LONG", "SHORT"}
        if in_position:
            decision = self._manage_position(candle, context, clock)
            self._day_bars.append(candle)
            self._previous_close = candle.close
            return decision
        if self._pending_entry:
            self._clear_position()
        if self._was_in_position:
            self._clear_position()
        self._was_in_position = False

        if self._orb_high is None or self._orb_low is None or clock < self.entry_end:
            self._day_bars.append(candle)
            self._previous_close = candle.close
            return StrategyDecision(Signal.HOLD, "Waiting for ORB or entry window")
        if clock >= self.entry_end or (cfg.skip_tuesday and local.weekday() == 1):
            self._day_bars.append(candle)
            self._previous_close = candle.close
            return StrategyDecision(Signal.HOLD, "Entry window closed or weekday filtered")
        if self._trades_today >= cfg.max_trades_per_day or self._atr is None:
            self._day_bars.append(candle)
            self._previous_close = candle.close
            return StrategyDecision(Signal.HOLD, "Trade limit reached or ATR warming up")

        orb_height = max(self._orb_high - self._orb_low, 0.01)
        orb_atr_ok = self._orb_atr_ok(orb_height)
        inside_va = self._inside_prior_va()
        va_block = self._extra and cfg.use_prior_value_area and cfg.prior_va_mode == "Block Inside VA" and inside_va
        if not orb_atr_ok or va_block:
            self._day_bars.append(candle)
            self._previous_close = candle.close
            return StrategyDecision(Signal.HOLD, "Optional ORB context filter blocked the session")

        if self._extra and cfg.max_extension_enabled:
            ext = max(cfg.min_extension, min(orb_height * cfg.max_extension_orb_multiple, cfg.max_extension))
            if candle.high > self._orb_high + ext:
                self._bull_exhausted = True
                if self._state in (1, 2): self._reset_setup()
            if candle.low < self._orb_low - ext:
                self._bear_exhausted = True
                if self._state in (-1, -2): self._reset_setup()

        rvol = self._rvol()
        has_volume = self._vwap_volume > 0
        effective_rvol = max(cfg.rvol_min, cfg.rvol_min_balanced) if self._extra and cfg.use_prior_value_area and cfg.prior_va_mode == "Tighten RVOL Inside VA" and inside_va else cfg.rvol_min
        rvol_ok = not cfg.require_rvol or (rvol is not None and rvol >= effective_rvol) if has_volume else not cfg.fail_closed_no_volume
        vwap = self._vwap()
        vwap_long_ok = not cfg.require_vwap or (vwap is not None and candle.close > vwap) if has_volume else not cfg.fail_closed_no_volume
        vwap_short_ok = not cfg.require_vwap or (vwap is not None and candle.close < vwap) if has_volume else not cfg.fail_closed_no_volume

        span = max(candle.high - candle.low, 1e-12)
        body_ratio = abs(candle.close - candle.open) / span
        lower_wick = (min(candle.open, candle.close) - candle.low) / span
        upper_wick = (candle.high - max(candle.open, candle.close)) / span
        close_buffer = cfg.displacement_close_atr * self._atr
        if self._state == 0:
            bullish = candle.close > self._orb_high + close_buffer and span >= cfg.displacement_range_atr * self._atr and body_ratio >= cfg.displacement_body_ratio and candle.close > candle.open and rvol_ok
            bearish = candle.close < self._orb_low - close_buffer and span >= cfg.displacement_range_atr * self._atr and body_ratio >= cfg.displacement_body_ratio and candle.close < candle.open and rvol_ok
            if bullish and not (self._extra and cfg.max_extension_enabled and self._bull_exhausted):
                self._state, self._break_index = 1, self._bars_seen
                self._retest_extreme = None
            elif bearish and not (self._extra and cfg.max_extension_enabled and self._bear_exhausted):
                self._state, self._break_index = -1, self._bars_seen
                self._retest_extreme = None
        else:
            decision = self._scan_retest(candle, body_ratio, lower_wick, upper_wick, vwap_long_ok, vwap_short_ok, inside_va,
                                         prior_bar_high, prior_bar_low)
            if decision is not None:
                self._day_bars.append(candle)
                self._previous_close = candle.close
                return decision

        self._day_bars.append(candle)
        self._previous_close = candle.close
        return StrategyDecision(Signal.HOLD, "No confirmed ORB retest")

    def _scan_retest(self, candle: Candle, body_ratio: float, lower_wick: float, upper_wick: float,
                     vwap_long_ok: bool, vwap_short_ok: bool, inside_va: bool,
                     prior_bar_high: float | None, prior_bar_low: float | None) -> StrategyDecision | None:
        cfg = self.config
        assert self._orb_high is not None and self._orb_low is not None and self._atr is not None
        assert self._break_index is not None
        since_break = self._bars_seen - self._break_index
        if since_break > cfg.max_retest_bars:
            self._reset_setup()
            return None
        if self._state > 0:
            if candle.close < self._orb_high - cfg.invalidation_buffer_atr * self._atr:
                self._reset_setup(); return None
            if self._state == 1 and since_break >= cfg.min_retest_separation and candle.low <= self._orb_high + cfg.retest_buffer_atr * self._atr:
                self._state, self._touch_index, self._retest_extreme = 2, self._bars_seen, candle.low
            elif self._state == 2:
                self._retest_extreme = min(self._retest_extreme or candle.low, candle.low)
            if self._state == 2:
                if self._touch_index is not None and self._bars_seen - self._touch_index > cfg.confirmation_window:
                    self._reset_setup(); return None
                reject = candle.close > candle.open and candle.close > self._orb_high and lower_wick >= cfg.rejection_wick
                momentum = candle.close > candle.open and candle.close > self._orb_high and prior_bar_high is not None and candle.close > prior_bar_high and body_ratio >= cfg.confirmation_body
                poc_ok = not (self._extra and cfg.use_orb_poc_anchor) or self._orb_poc is None or (self._retest_extreme is not None and self._retest_extreme >= self._orb_poc)
                if (reject or momentum) and vwap_long_ok and poc_ok:
                    stop = min(self._retest_extreme or candle.low, self._orb_high) - cfg.stop_padding
                    risk = candle.close - stop
                    self._reset_setup()
                    if cfg.min_stop <= risk <= cfg.max_stop and self._liquidity_ok(True, candle.close, risk):
                        return self._entry(Signal.BUY, stop, candle.close + risk * cfg.reward_risk, "Bullish ORB retest confirmed")
        else:
            if candle.close > self._orb_low + cfg.invalidation_buffer_atr * self._atr:
                self._reset_setup(); return None
            if self._state == -1 and since_break >= cfg.min_retest_separation and candle.high >= self._orb_low - cfg.retest_buffer_atr * self._atr:
                self._state, self._touch_index, self._retest_extreme = -2, self._bars_seen, candle.high
            elif self._state == -2:
                self._retest_extreme = max(self._retest_extreme or candle.high, candle.high)
            if self._state == -2:
                if self._touch_index is not None and self._bars_seen - self._touch_index > cfg.confirmation_window:
                    self._reset_setup(); return None
                reject = candle.close < candle.open and candle.close < self._orb_low and upper_wick >= cfg.rejection_wick
                momentum = candle.close < candle.open and candle.close < self._orb_low and prior_bar_low is not None and candle.close < prior_bar_low and body_ratio >= cfg.confirmation_body
                poc_ok = not (self._extra and cfg.use_orb_poc_anchor) or self._orb_poc is None or (self._retest_extreme is not None and self._retest_extreme <= self._orb_poc)
                if (reject or momentum) and vwap_short_ok and poc_ok:
                    stop = max(self._retest_extreme or candle.high, self._orb_low) + cfg.stop_padding
                    risk = stop - candle.close
                    self._reset_setup()
                    if cfg.min_stop <= risk <= cfg.max_stop and self._liquidity_ok(False, candle.close, risk):
                        return self._entry(Signal.SELL, stop, candle.close - risk * cfg.reward_risk, "Bearish ORB retest confirmed")
        return None

    def _entry(self, signal: Signal, stop: float, target: float, reason: str) -> StrategyDecision:
        self._active_stop, self._active_target = stop, target
        self._initial_risk = abs(target - stop) / (self.config.reward_risk + 1)
        self._trades_today += 1
        self._was_in_position = False
        self._pending_entry = True
        self._lock_tier = 0
        return StrategyDecision(signal, reason, stop, target)

    def _manage_position(self, candle: Candle, context: StrategyContext, clock: time) -> StrategyDecision:
        side = context.position_side
        entry = context.average_price or candle.close
        if self._pending_entry:
            self._entry_bar = self._bars_seen
            fill_risk = abs(entry - (self._active_stop or entry))
            self._initial_risk = fill_risk
            if fill_risk > 0:
                direction = 1 if side == "LONG" else -1
                self._active_target = entry + direction * fill_risk * self.config.reward_risk
            self._max_favorable = 0.0
            self._was_in_position = True
            self._pending_entry = False
        favorable = max(0.0, candle.high - entry) if side == "LONG" else max(0.0, entry - candle.low)
        self._max_favorable = max(self._max_favorable, favorable)
        risk = max(self._initial_risk or 0.0, 1e-9)
        cfg = self.config
        if cfg.use_stepped_lock and cfg.extra_filters:
            if self._lock_tier < 2 and self._max_favorable >= cfg.step_two_trigger_r * risk:
                lock = max(cfg.step_two_lock_r * risk, cfg.lock_floor_points)
                self._active_stop = max(self._active_stop or 0, entry + lock) if side == "LONG" else min(self._active_stop or float("inf"), entry - lock)
                self._lock_tier = 2
            elif self._lock_tier < 1 and self._max_favorable >= cfg.step_one_trigger_r * risk:
                lock = max(cfg.step_one_lock_r * risk, cfg.lock_floor_points)
                self._active_stop = max(self._active_stop or 0, entry + lock) if side == "LONG" else min(self._active_stop or float("inf"), entry - lock)
                self._lock_tier = 1
        elif cfg.use_breakeven_lock and self._max_favorable >= cfg.breakeven_trigger_r * risk:
            self._active_stop = max(self._active_stop or 0, entry + cfg.breakeven_lock_points) if side == "LONG" else min(self._active_stop or float("inf"), entry - cfg.breakeven_lock_points)
        if clock >= self.eod_start:
            return StrategyDecision(Signal.EXIT, "NSE session square-off", self._active_stop, self._active_target)
        if self._active_stop is not None and ((side == "LONG" and candle.low <= self._active_stop) or (side == "SHORT" and candle.high >= self._active_stop)):
            return StrategyDecision(Signal.EXIT, "Protective or trailing stop touched", self._active_stop, self._active_target)
        if self._active_target is not None and ((side == "LONG" and candle.high >= self._active_target) or (side == "SHORT" and candle.low <= self._active_target)):
            return StrategyDecision(Signal.EXIT, "Risk/reward target touched", self._active_stop, self._active_target)
        if cfg.use_stagnation_exit and self._lock_tier == 0 and self._entry_bar is not None and self._bars_seen - self._entry_bar >= cfg.stagnation_bars and self._max_favorable < cfg.stagnation_min_r * risk:
            return StrategyDecision(Signal.EXIT, "Stagnation exit", self._active_stop, self._active_target)
        return StrategyDecision(Signal.HOLD, "Manage open ORB trade", self._active_stop, self._active_target)

    def _update_indicators(self, candle: Candle) -> None:
        cfg = self.config
        tr = candle.high - candle.low if self._previous_close is None else max(candle.high - candle.low, abs(candle.high - self._previous_close), abs(candle.low - self._previous_close))
        self._true_ranges.append(tr)
        if len(self._true_ranges) == cfg.atr_length:
            value = sum(self._true_ranges) / cfg.atr_length if self._atr is None else (self._atr * (cfg.atr_length - 1) + tr) / cfg.atr_length
            self._atr = value
        self._volumes.append(candle.volume)
        self._vwap_pv += ((candle.high + candle.low + candle.close) / 3) * candle.volume
        self._vwap_volume += candle.volume
        self._previous_bar_high, self._previous_bar_low = candle.high, candle.low

    def _rvol(self) -> float | None:
        if len(self._volumes) < self.config.rvol_length:
            return None
        mean = sum(self._volumes) / len(self._volumes)
        return self._volumes[-1] / mean if mean > 0 else None

    def _vwap(self) -> float | None:
        return self._vwap_pv / self._vwap_volume if self._vwap_volume > 0 else None

    def _inside_prior_va(self) -> bool:
        return self._orb_close is not None and self._previous_vah is not None and self._previous_val is not None and self._previous_val <= self._orb_close <= self._previous_vah

    def _orb_atr_ok(self, height: float) -> bool:
        if not (self._extra and self.config.use_orb_atr_gate) or self._daily_atr is None or self._daily_atr <= 0:
            return True
        ratio = height / self._daily_atr
        return self.config.min_orb_atr <= ratio <= self.config.max_orb_atr

    def _liquidity_ok(self, is_long: bool, entry: float, risk: float) -> bool:
        cfg = self.config
        if not (self._extra and cfg.use_liquidity_guard):
            return True
        wall = self._previous_high if is_long else self._previous_low
        if wall is not None and ((wall > entry and is_long) or (wall < entry and not is_long)) and abs(wall - entry) < cfg.liquidity_clear_r * risk:
            return False
        if cfg.include_value_area_walls:
            wall = self._previous_vah if is_long else self._previous_val
            if wall is not None and ((wall > entry and is_long) or (wall < entry and not is_long)) and abs(wall - entry) < cfg.liquidity_clear_r * risk:
                return False
        return True

    def _profile(self, candles: list[Candle]) -> tuple[float | None, float | None, float | None]:
        if not candles:
            return None, None, None
        step = self.config.value_area_row_points
        floor_price = min(c.low for c in candles)
        ceil_price = max(c.high for c in candles)
        if ceil_price <= floor_price:
            return floor_price, ceil_price, floor_price
        bins = [0.0] * (int((ceil_price - floor_price) // step) + 2)
        for c in candles:
            low_bin = max(0, int((c.low - floor_price) // step))
            high_bin = min(len(bins) - 1, int((c.high - floor_price) // step))
            v = c.volume if c.volume > 0 else 1.0
            each = v / (high_bin - low_bin + 1)
            for idx in range(low_bin, high_bin + 1): bins[idx] += each
        poc_idx = max(range(len(bins)), key=bins.__getitem__)
        total = sum(bins)
        lo = hi = poc_idx
        cumulative = bins[poc_idx]
        target = total * self.config.value_area_percent / 100
        while cumulative < target and (lo > 0 or hi < len(bins) - 1):
            up = bins[hi + 1] if hi + 1 < len(bins) else -1
            down = bins[lo - 1] if lo > 0 else -1
            if up >= down and hi + 1 < len(bins): hi += 1; cumulative += up
            elif lo > 0: lo -= 1; cumulative += down
            else: break
        return floor_price + (poc_idx + .5) * step, min(ceil_price, floor_price + (hi + 1) * step), max(floor_price, floor_price + lo * step)

    def _finish_day(self) -> None:
        if self._day_bars:
            high = max(c.high for c in self._day_bars)
            low = min(c.low for c in self._day_bars)
            previous_close = self._previous_day[-1].close if self._previous_day else self._day_bars[0].open
            day_tr = max(high - low, abs(high - previous_close), abs(low - previous_close))
            self._daily_true_ranges.append(day_tr)
            if len(self._daily_true_ranges) == 14:
                self._daily_atr = sum(self._daily_true_ranges) / 14 if self._daily_atr is None else (self._daily_atr * 13 + day_tr) / 14
            self._previous_day = self._day_bars
            self._previous_high = high
            self._previous_low = low
            if self._extra and self.config.use_prior_value_area:
                _, self._previous_vah, self._previous_val = self._profile(self._day_bars)

    def _reset_setup(self) -> None:
        self._state = 0
        self._break_index = self._touch_index = None
        self._retest_extreme = None

    def _clear_position(self) -> None:
        self._active_stop = self._active_target = self._initial_risk = None
        self._entry_bar = None
        self._max_favorable = 0.0
        self._lock_tier = 0
        self._pending_entry = False

    def _reset_day(self, session_date: date) -> None:
        self._date = session_date
        self._orb_high = self._orb_low = self._orb_close = self._orb_poc = None
        self._orb_bars, self._day_bars = [], []
        self._reset_setup()
        self._bull_exhausted = self._bear_exhausted = False
        self._trades_today = 0
        self._vwap_pv = self._vwap_volume = 0.0

    def dump_state(self) -> dict[str, object]:
        return {
            "version": 2,
            "config": asdict(self.config),
            "values": {
                name: self._encode_state_value(value)
                for name, value in vars(self).items()
                if name != "config"
            },
        }

    @classmethod
    def _encode_state_value(cls, value: object) -> object:
        if isinstance(value, Candle):
            return {
                "__type__": "candle",
                "symbol": value.symbol,
                "timeframe": value.timeframe,
                "timestamp": value.timestamp.isoformat(),
                "open": value.open,
                "high": value.high,
                "low": value.low,
                "close": value.close,
                "volume": value.volume,
            }
        if isinstance(value, date):
            return {"__type__": "date", "value": value.isoformat()}
        if isinstance(value, deque):
            return [cls._encode_state_value(item) for item in value]
        if isinstance(value, list):
            return [cls._encode_state_value(item) for item in value]
        return value

    @staticmethod
    def _decode_state_value(value: object) -> object:
        if isinstance(value, list):
            return [NiftyOrbStrategy._decode_state_value(item) for item in value]
        if isinstance(value, dict):
            if value.get("__type__") == "date":
                return date.fromisoformat(str(value["value"]))
            if value.get("__type__") == "candle":
                return Candle(
                    str(value["symbol"]),
                    str(value["timeframe"]),
                    datetime.fromisoformat(str(value["timestamp"])),
                    float(value["open"]),
                    float(value["high"]),
                    float(value["low"]),
                    float(value["close"]),
                    float(value["volume"]),
                )
        return value

    def restore_state(self, state: dict[str, object]) -> None:
        if state.get("version") != 2:
            raise ValueError("Unsupported NIFTY ORB state version")
        if state.get("config") != asdict(self.config):
            raise ValueError("Saved NIFTY ORB configuration does not match the selected strategy")
        values = state.get("values")
        expected = set(vars(self)) - {"config"}
        if not isinstance(values, dict) or set(values) != expected:
            raise ValueError("Saved NIFTY ORB state is incomplete or has unknown fields")

        for name, saved in values.items():
            decoded = self._decode_state_value(saved)
            if name in {"_true_ranges", "_daily_true_ranges", "_volumes"}:
                maxlen = self.config.atr_length if name == "_true_ranges" else 14 if name == "_daily_true_ranges" else self.config.rvol_length
                setattr(self, name, deque((float(item) for item in decoded), maxlen=maxlen))
            elif name in {"_orb_bars", "_day_bars", "_previous_day"}:
                if not isinstance(decoded, list) or any(not isinstance(item, Candle) for item in decoded):
                    raise ValueError(f"Invalid candle history in saved NIFTY ORB state: {name}")
                setattr(self, name, decoded)
            else:
                setattr(self, name, decoded)


class NiftyOrbBaseStrategy(NiftyOrbStrategy):
    strategy_id = "nifty-orb-base"

    def __init__(self) -> None:
        super().__init__(OrbConfig())


class NiftyOrbExtraFiltersStrategy(NiftyOrbStrategy):
    strategy_id = "nifty-orb-extra-filters"

    def __init__(self) -> None:
        super().__init__(OrbConfig(extra_filters=True, use_stepped_lock=True, use_breakeven_lock=False,
                                   use_prior_value_area=False, use_liquidity_guard=False,
                                   use_orb_atr_gate=False, use_orb_poc_anchor=False))
