"""Multi-symbol replay backtest of the registry strategies (M15/M5 analysis, M3 scan).

Builds M3/M5/M15 candles from M1 history, replays the live strategy on every closed
M3 candle with the same per-instrument rules the worker uses (sessions, weekend,
rollover, spread caps, one position per symbol, per-symbol daily cap, cooldown,
global daily trade cap), and manages exits on M1 bars (SL checked before TP).
Strategies with an indicator exit (Ema-20-Low-High) also close on the
first candle close (on the entry timeframe) that fires their rule, at that close, like the worker's
indicator-exit job.

Results are reported in R multiples (1R = the risk of one trade), so they are
independent of account size. Equity compounding uses --risk-percent.

Usage (Windows, MT5 terminal logged in, worker .env configured):
    python -m backtest.smc_replay --mt5 --symbols XAUUSDm --days 30 --strategies Ema-20-Low-High
Offline from an M1 CSV (backtest.data_loader format):
    python -m backtest.smc_replay --csv data/XAUUSDc_M1.csv
"""

from __future__ import annotations

import argparse
import inspect
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from app.jobs.indicator_exit import EXIT_RULES
from app.market.instruments import resolve_instrument_profile
from app.mt5.market_data import CandleBar, SupportedTimeframe
from app.strategy.ema_20_low_high import EMA_HISTORY_BARS
from app.strategy.registry import STRATEGY_CLASSES
from app.strategy.signal import StrategyContext

# Typical Exness spreads (price units) used when replaying closed candles
DEFAULT_SPREADS: dict[str, Decimal] = {
    "GOLD": Decimal("0.20"),
    "SILVER": Decimal("0.025"),
    "CRYPTO": Decimal("15.00"),
    "OTHER": Decimal("0.0002"),
}
DEFAULT_DIGITS: dict[str, int] = {"GOLD": 2, "SILVER": 3, "CRYPTO": 2, "OTHER": 5}


@dataclass
class ReplayConfig:
    risk_percent: Decimal = Decimal("0.50")
    max_daily_trades: int = 7
    max_trades_per_symbol: int = 3
    symbol_cooldown_minutes: int = 15
    max_open_positions: int = 3
    gold_max_spread: Decimal = Decimal("0.50")


@dataclass
class ReplayTrade:
    symbol: str
    direction: Literal["BUY", "SELL"]
    opened_at: datetime
    closed_at: datetime
    entry: Decimal
    stop_loss: Decimal
    take_profit: Decimal
    exit_price: Decimal
    r_multiple: Decimal
    exit_reason: Literal["SL", "TP", "RULE", "END_OF_DATA"]
    grade: str
    strategy: str = "Ema-20-Low-High"


@dataclass
class _Open:
    symbol: str
    direction: Literal["BUY", "SELL"]
    opened_at: datetime
    entry: Decimal
    stop_loss: Decimal
    take_profit: Decimal
    risk: Decimal
    grade: str
    spread: Decimal = Decimal("0")
    strategy: str = "Ema-20-Low-High"
    timeframe: str = "M5"


@dataclass
class ReplayReport:
    trades: list[ReplayTrade] = field(default_factory=list)
    days: int = 0

    @property
    def total(self) -> int:
        return len(self.trades)

    @property
    def wins(self) -> int:
        return sum(1 for t in self.trades if t.r_multiple > 0)

    @property
    def total_r(self) -> Decimal:
        return sum((t.r_multiple for t in self.trades), Decimal("0"))

    def max_consecutive_losses(self) -> int:
        worst = run = 0
        for t in sorted(self.trades, key=lambda x: x.closed_at):
            run = run + 1 if t.r_multiple <= 0 else 0
            worst = max(worst, run)
        return worst

    def max_drawdown_r(self) -> Decimal:
        peak = equity = Decimal("0")
        dd = Decimal("0")
        for t in sorted(self.trades, key=lambda x: x.closed_at):
            equity += t.r_multiple
            peak = max(peak, equity)
            dd = max(dd, peak - equity)
        return dd

    def compounded_return_percent(self, risk_percent: Decimal) -> Decimal:
        eq = Decimal("1")
        for t in sorted(self.trades, key=lambda x: x.closed_at):
            eq *= Decimal("1") + t.r_multiple * risk_percent / Decimal("100")
        return (eq - 1) * 100


def resample(bars: list[CandleBar], minutes: int, tf: SupportedTimeframe) -> list[CandleBar]:
    """Aggregate chronological lower-timeframe bars into `minutes` buckets (UTC-aligned)."""
    out: list[CandleBar] = []
    bucket: list[CandleBar] = []
    bucket_start: datetime | None = None
    for b in sorted(bars, key=lambda x: x.candle_time):
        t = b.candle_time.astimezone(UTC)
        start = t.replace(minute=(t.minute // minutes) * minutes, second=0, microsecond=0)
        if bucket_start is not None and start != bucket_start:
            out.append(_merge(bucket, bucket_start, tf))
            bucket = []
        bucket_start = start
        bucket.append(b)
    if bucket and bucket_start is not None:
        out.append(_merge(bucket, bucket_start, tf))
    return out


def _merge(bucket: list[CandleBar], start: datetime, tf: SupportedTimeframe) -> CandleBar:
    return CandleBar(
        symbol=bucket[0].symbol,
        timeframe=tf,
        candle_time=start,
        open=bucket[0].open,
        high=max(b.high for b in bucket),
        low=min(b.low for b in bucket),
        close=bucket[-1].close,
        volume=sum((b.volume for b in bucket), Decimal("0")),
    )


def _closed_until(bars: list[CandleBar], minutes: int, now: datetime, start_idx: int) -> int:
    """Advance a cursor to the count of bars fully closed at `now`."""
    i = start_idx
    while i < len(bars) and bars[i].candle_time + timedelta(minutes=minutes) <= now:
        i += 1
    return i


def _check_exit(pos: _Open, bar: CandleBar) -> tuple[Decimal, Literal["SL", "TP"]] | None:
    if pos.direction == "BUY":
        if bar.low <= pos.stop_loss:
            return pos.stop_loss, "SL"
        if bar.high >= pos.take_profit:
            return pos.take_profit, "TP"
    else:
        # Candles are BID prices; a SELL is closed at the ASK (= bid + spread)
        if bar.high + pos.spread >= pos.stop_loss:
            return pos.stop_loss, "SL"
        if bar.low + pos.spread <= pos.take_profit:
            return pos.take_profit, "TP"
    return None


def _rule_exit(
    pos: _Open, bar: CandleBar, bars: list[CandleBar], index: dict[datetime, int]
) -> Decimal | None:
    """Close price when `bar` (M1) ends an entry-timeframe candle that fires the exit rule.

    `bars` / `index` are the candles of `pos.timeframe`.
    """
    minutes = 15 if pos.timeframe == "M15" else 5
    rule = EXIT_RULES.get(pos.strategy)
    end = bar.candle_time + timedelta(minutes=1)
    if rule is None or end.minute % minutes != 0:
        return None
    i = index.get(end - timedelta(minutes=minutes))
    if i is None or end <= pos.opened_at:
        return None
    history = bars[max(0, i + 1 - EMA_HISTORY_BARS) : i + 1]
    if not rule[0](history, pos.direction):
        return None
    # Candles are BID prices; a SELL is closed at the ASK
    return bar.close if pos.direction == "BUY" else bar.close + pos.spread


def _build(name: str, digits: int, params: dict[str, float] | None) -> Any:
    """Build a registry strategy; overrides are applied only where the class accepts them."""
    cls = STRATEGY_CLASSES[name]
    accepted: set[str] = set()
    for klass in getattr(cls, "__mro__", (cls,)):
        if "__init__" in vars(klass) and klass is not object:
            accepted |= set(inspect.signature(klass.__init__).parameters)
    kwargs = {k: v for k, v in (params or {}).items() if k in accepted}
    return cls(price_digits=digits, **kwargs)


def replay_symbols(
    m1_by_symbol: dict[str, list[CandleBar]],
    cfg: ReplayConfig | None = None,
    strategy: Any | None = None,
    spreads: dict[str, Decimal] | None = None,
    strategy_params: dict[str, float] | None = None,
    strategy_names: list[str] | None = None,
    entry_minutes: int = 3,
) -> ReplayReport:
    cfg = cfg or ReplayConfig()
    report = ReplayReport()

    # Pre-build timeframes and a global M3 event timeline across all symbols
    frames: dict[str, dict[str, list[CandleBar]]] = {}
    events: list[tuple[datetime, str, int]] = []
    band_index: dict[tuple[str, str], dict[datetime, int]] = {}
    for sym, m1 in m1_by_symbol.items():
        m1s = sorted(m1, key=lambda b: b.candle_time)
        # Entry bars (M3 by default; 1 -> M1 entries on the raw M1 bars)
        m3 = m1s if entry_minutes == 1 else resample(m1s, entry_minutes, "M3")
        frames[sym] = {
            "M1": m1s,
            "M3": m3,
            "M5": resample(m1s, 5, "M5"),
            "M15": resample(m1s, 15, "M15"),
        }
        for tf in ("M5", "M15"):
            band_index[(sym, tf)] = {b.candle_time: k for k, b in enumerate(frames[sym][tf])}
        for i, b in enumerate(m3):
            events.append((b.candle_time + timedelta(minutes=entry_minutes), sym, i))
    events.sort()
    if not events:
        return report

    cursors: dict[str, dict[str, int]] = {s: {"M1": 0, "M5": 0, "M15": 0} for s in frames}
    open_pos: dict[str, _Open] = {}
    last_trade: dict[str, datetime] = {}
    daily_total: dict[date, int] = defaultdict(int)
    daily_symbol: dict[tuple[date, str], int] = defaultdict(int)
    dedup: set[str] = set()
    trading_days: set[date] = set()
    names = strategy_names or list(STRATEGY_CLASSES)
    built: dict[str, list[Any]] = {}

    for now, sym, i3 in events:
        f = frames[sym]
        profile = resolve_instrument_profile(sym)
        trading_days.add(now.date())

        # Manage the open position for this symbol on M1 bars closed up to `now`
        c = cursors[sym]
        new_m1 = _closed_until(f["M1"], 1, now, c["M1"])
        if sym in open_pos:
            pos = open_pos[sym]
            for bar in f["M1"][c["M1"] : new_m1]:
                if bar.candle_time < pos.opened_at:
                    continue
                hit = _check_exit(pos, bar)
                if hit is None:
                    band_tf = "M15" if pos.timeframe == "M15" else "M5"
                    rule_price = _rule_exit(pos, bar, f[band_tf], band_index[(sym, band_tf)])
                    if rule_price is not None:
                        hit = (rule_price, "RULE")
                if hit is not None:
                    price, reason = hit
                    move = price - pos.entry if pos.direction == "BUY" else pos.entry - price
                    report.trades.append(
                        ReplayTrade(
                            symbol=sym,
                            direction=pos.direction,
                            opened_at=pos.opened_at,
                            closed_at=bar.candle_time + timedelta(minutes=1),
                            entry=pos.entry,
                            stop_loss=pos.stop_loss,
                            take_profit=pos.take_profit,
                            exit_price=price,
                            r_multiple=(move / pos.risk).quantize(Decimal("0.01")),
                            exit_reason=reason,
                            grade=pos.grade,
                            strategy=pos.strategy,
                        )
                    )
                    del open_pos[sym]
                    break
        c["M1"] = new_m1
        c["M5"] = _closed_until(f["M5"], 5, now, c["M5"])
        c["M15"] = _closed_until(f["M15"], 15, now, c["M15"])

        if sym in open_pos or len(open_pos) >= cfg.max_open_positions:
            continue
        day = now.date()
        if daily_total[day] >= cfg.max_daily_trades:
            continue
        if daily_symbol[(day, sym)] >= cfg.max_trades_per_symbol:
            continue
        last = last_trade.get(sym)
        if last is not None and now < last + timedelta(minutes=cfg.symbol_cooldown_minutes):
            continue

        m3 = f["M3"][max(0, i3 - 119) : i3 + 1]
        m5 = f["M5"][max(0, c["M5"] - 200) : c["M5"]]
        m5_history = f["M5"][max(0, c["M5"] - EMA_HISTORY_BARS) : c["M5"]]
        m15 = f["M15"][max(0, c["M15"] - 260) : c["M15"]]
        spread = (spreads or {}).get(sym, DEFAULT_SPREADS[profile.asset_class])
        close = m3[-1].close
        max_spread = profile.max_spread if profile.max_spread is not None else cfg.gold_max_spread

        if strategy is not None:
            strategies: list[Any] = [strategy]
        else:
            if sym not in built:
                built[sym] = [
                    _build(name, DEFAULT_DIGITS[profile.asset_class], strategy_params)
                    for name in names
                ]
            strategies = built[sym]
        ctx = StrategyContext(
            symbol=sym,
            m15_bars=m15,
            m5_bars=m5,
            m3_bars=m3,
            m5_history_bars=m5_history,
            current_bid=close,
            current_ask=close + spread,
            max_spread=max_spread,
            now_utc=now,
            allowed_sessions=list(profile.allowed_sessions),
            enforce_rollover=profile.enforce_rollover,
            weekend_closed=profile.weekend_closed,
            existing_dedup_keys=dedup,
        )
        cand = None
        for strat in strategies:
            found = strat.evaluate(ctx)
            if found is None:
                continue
            # Correlation guard (same group, same direction)
            if any(
                o.direction == found.direction
                and resolve_instrument_profile(o.symbol).correlation_group
                == profile.correlation_group
                for o in open_pos.values()
            ):
                continue
            cand = found
            break
        if cand is None:
            continue

        dedup.add(cand.dedup_key)
        dedup.add(str(cand.indicators.get("setupKey") or cand.indicators.get("poiKey", "")))
        risk = abs(cand.entry_reference - cand.stop_loss)
        open_pos[sym] = _Open(
            symbol=sym,
            direction=cand.direction,
            opened_at=now,
            entry=cand.entry_reference,
            stop_loss=cand.stop_loss,
            take_profit=cand.take_profit,
            risk=risk,
            grade=str(cand.indicators.get("grade", "?")),
            spread=spread,
            strategy=cand.strategy_name,
            timeframe=cand.timeframe,
        )
        last_trade[sym] = now
        daily_total[day] += 1
        daily_symbol[(day, sym)] += 1

    # Close anything still open at the last available price
    for sym, pos in open_pos.items():
        last_bar = frames[sym]["M1"][-1]
        price = last_bar.close
        move = price - pos.entry if pos.direction == "BUY" else pos.entry - price
        report.trades.append(
            ReplayTrade(
                symbol=sym,
                direction=pos.direction,
                opened_at=pos.opened_at,
                closed_at=last_bar.candle_time,
                entry=pos.entry,
                stop_loss=pos.stop_loss,
                take_profit=pos.take_profit,
                exit_price=price,
                r_multiple=(move / pos.risk).quantize(Decimal("0.01")),
                exit_reason="END_OF_DATA",
                grade=pos.grade,
                strategy=pos.strategy,
            )
        )
    report.days = len({d for d in trading_days if d.weekday() < 5}) or len(trading_days)
    return report


def format_report(report: ReplayReport, cfg: ReplayConfig) -> str:
    lines = ["", "=== Multi-strategy replay (M15/M5 analysis, M3 entry) ==="]
    if report.total == 0:
        lines.append("No trades triggered in this sample.")
        return "\n".join(lines)
    win_rate = report.wins / report.total * 100
    per_day = report.total / max(1, report.days)
    lines += [
        f"Trades: {report.total}  |  Weekdays: {report.days}  |  Avg trades/day: {per_day:.2f}",
        f"Win rate: {win_rate:.1f}%  |  Total: {report.total_r:+.2f}R  |  "
        f"Avg: {report.total_r / report.total:+.3f}R/trade",
        f"Max consecutive losses: {report.max_consecutive_losses()}  |  "
        f"Max drawdown: {report.max_drawdown_r():.2f}R",
        f"Compounded return @ {cfg.risk_percent}% risk: "
        f"{report.compounded_return_percent(cfg.risk_percent):+.2f}%",
        "",
        "Per symbol:",
    ]
    by_sym: dict[str, list[ReplayTrade]] = defaultdict(list)
    for t in report.trades:
        by_sym[t.symbol].append(t)
    for sym, ts in sorted(by_sym.items()):
        wins = sum(1 for t in ts if t.r_multiple > 0)
        total_r = sum((t.r_multiple for t in ts), Decimal("0"))
        lines.append(
            f"  {sym:<10} trades={len(ts):<4} win={wins / len(ts) * 100:5.1f}%  "
            f"total={total_r:+.2f}R"
        )
    lines.append("")
    lines.append("Per strategy:")
    by_strat: dict[str, list[ReplayTrade]] = defaultdict(list)
    for t in report.trades:
        by_strat[t.strategy].append(t)
    for name, ts in sorted(by_strat.items()):
        wins = sum(1 for t in ts if t.r_multiple > 0)
        total_r = sum((t.r_multiple for t in ts), Decimal("0"))
        lines.append(
            f"  {name:<15} trades={len(ts):<4} win={wins / len(ts) * 100:5.1f}%  "
            f"total={total_r:+.2f}R  avg={total_r / len(ts):+.3f}R"
        )
    lines.append("")
    lines.append("By grade:")
    by_grade: dict[str, list[ReplayTrade]] = defaultdict(list)
    for t in report.trades:
        by_grade[t.grade].append(t)
    for grade, ts in sorted(by_grade.items()):
        wins = sum(1 for t in ts if t.r_multiple > 0)
        lines.append(f"  {grade:<3} trades={len(ts):<4} win={wins / len(ts) * 100:5.1f}%")
    return "\n".join(lines)


def _load_from_mt5(symbols: list[str], days: int) -> dict[str, list[CandleBar]]:
    """Load `days` of closed M1 bars, paging backwards past the terminal's Max-bars limit."""
    from app.config import WorkerConfig
    from app.mt5.client import MT5Client
    from app.mt5.market_data import detect_live_server_offset, mt5_epoch_to_utc

    chunk = 40_000
    config = WorkerConfig()
    client = MT5Client(terminal_path=config.mt5_terminal_path)
    client.ensure_connected()
    try:
        out: dict[str, list[CandleBar]] = {}
        for sym in symbols:
            client.symbol_select(sym, True)
            offset = detect_live_server_offset(client, sym)
            tick = client.symbol_info_tick(sym)
            if tick is None:
                print(f"WARNING: no tick for {sym} (check symbol name)")
                continue
            # copy_rates_from interprets the date in server time: page from the live tick
            end_epoch = int(tick.time)
            oldest_wanted = end_epoch - days * 86400
            rows_by_time: dict[int, Any] = {}
            while end_epoch > oldest_wanted:
                rates = client.copy_rates_from(
                    sym, 1, datetime.fromtimestamp(end_epoch, tz=UTC), chunk
                )
                if rates is None or len(rates) == 0:
                    break
                for row in rates:
                    rows_by_time[int(row["time"])] = row
                first = int(rates[0]["time"])
                if first >= end_epoch:
                    break
                end_epoch = first - 60
            current_minute = (int(tick.time) // 60) * 60
            bars = [
                CandleBar(
                    symbol=sym,
                    timeframe="M1",
                    candle_time=mt5_epoch_to_utc(t, offset),
                    open=Decimal(str(r["open"])),
                    high=Decimal(str(r["high"])),
                    low=Decimal(str(r["low"])),
                    close=Decimal(str(r["close"])),
                    volume=Decimal(str(r["tick_volume"])),
                )
                for t, r in sorted(rows_by_time.items())
                if oldest_wanted <= t < current_minute  # closed bars only
            ]
            if not bars:
                print(f"WARNING: no M1 history for {sym} (check symbol name)")
                continue
            out[sym] = bars
            span = (bars[-1].candle_time - bars[0].candle_time).days
            print(f"Loaded {len(bars)} M1 bars for {sym} ({span} days)")
        return out
    finally:
        client.shutdown()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Multi-symbol strategy replay")
    parser.add_argument("--mt5", action="store_true", help="Load M1 history from MT5")
    parser.add_argument("--symbols", type=str, default="XAUUSDc,XAGUSDc,BTCUSDc")
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--csv", type=str, action="append", help="M1 CSV file(s)")
    parser.add_argument("--risk-percent", type=str, default="0.50")
    parser.add_argument("--max-daily-trades", type=int, default=7)
    parser.add_argument(
        "--param",
        action="append",
        default=[],
        help="Strategy override, e.g. --param min_score=3 --param m5_pullback_bars=10",
    )
    parser.add_argument(
        "--strategies",
        type=str,
        default="Ema-20-Low-High",
        help="Comma list from: " + ",".join(STRATEGY_CLASSES) + " (or 'all')",
    )
    parser.add_argument("--save-csv-dir", type=str, default=None, help="Save loaded M1 data")
    args = parser.parse_args(argv)

    if args.mt5:
        data = _load_from_mt5([s.strip() for s in args.symbols.split(",") if s.strip()], args.days)
    elif args.csv:
        from backtest.data_loader import load_candles_csv

        data = defaultdict(list)
        for path in args.csv:
            for bar in load_candles_csv(path):
                data[bar.symbol].append(bar)
    else:
        parser.error("use --mt5 or --csv")
        return 2

    cfg = ReplayConfig(
        risk_percent=Decimal(args.risk_percent), max_daily_trades=args.max_daily_trades
    )
    if args.save_csv_dir:
        from backtest.data_loader import save_candles_csv

        for sym, bars in data.items():
            save_candles_csv(bars, f"{args.save_csv_dir}/{sym}_M1.csv")
    params: dict[str, float] = {}
    for item in args.param:
        key, _, raw = item.partition("=")
        params[key.strip()] = int(raw) if raw.strip().lstrip("-").isdigit() else float(raw)
    names = (
        list(STRATEGY_CLASSES)
        if args.strategies.strip() == "all"
        else [n.strip() for n in args.strategies.split(",") if n.strip()]
    )
    unknown = [n for n in names if n not in STRATEGY_CLASSES]
    if unknown:
        parser.error(f"unknown strategies: {unknown}")
    report = replay_symbols(
        dict(data), cfg, strategy_params=params or None, strategy_names=names
    )
    print(format_report(report, cfg))
    return 0


if __name__ == "__main__":
    sys.exit(main())
