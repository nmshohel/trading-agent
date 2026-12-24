"""Trading worker entrypoint — multi-symbol live loop (MT5 sync, SSE, M3 SMC scanner, execution)."""

from __future__ import annotations

import argparse
import signal
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx

from app.ai.client import AiAnalyzer
from app.api_client import WorkerApiClient
from app.config import WorkerConfig
from app.jobs.command_consumer import process_pending_commands
from app.jobs.indicator_exit import (
    EXIT_RULE_STRATEGIES,
    IndicatorExitTracker,
    run_indicator_exits,
)
from app.jobs.market_scan import run_market_scan
from app.jobs.position_sync import run_position_sync
from app.jobs.proposal_expiry import run_proposal_expiry
from app.market.candles import CandleSyncTracker, QuoteThrottler
from app.market.features import parse_blackouts
from app.market.instruments import (
    effective_deviation_points,
    effective_max_spread,
    resolve_instrument_profile,
)
from app.monitoring.health import build_heartbeat_payload, sync_and_heartbeat
from app.monitoring.logging import get_logger
from app.monitoring.telegram import (
    ClosedPositionWatcher,
    TelegramNotifier,
    build_notifier,
)
from app.mt5.account import AccountVerificationError, verify_account
from app.mt5.client import MT5Client, MT5ConnectionError
from app.mt5.execution import _build_risk_snapshot, reconcile_stuck_states
from app.mt5.market_data import (
    SupportedTimeframe,
    detect_live_server_offset,
    fetch_closed_candles,
    fetch_live_tick,
)
from app.mt5.symbols import SymbolVerificationError, verify_symbol
from app.queue.locks import ExecutionLockManager
from app.queue.pubsub import SseEventPublisher
from app.queue.streams import TradingCommandStream
from app.risk.exposure import OpenExposure, bot_exposures, correlated_blocked_directions
from app.strategy.base import BaseStrategy
from app.strategy.ema_21_144 import EMA_HISTORY_BARS
from app.strategy.registry import MULTI_SYMBOL_STRATEGIES, build_multi_symbol_strategy
from app.strategy.xauusd_ew_v1 import XauusdElliottWaveV1Strategy
from app.strategy.xauusd_v1 import XauusdV1Strategy

logger = get_logger("trading_worker.main")
SYNC_TIMEFRAMES: tuple[SupportedTimeframe, ...] = ("M3", "M5", "M15", "H1")
LEGACY_GOLD_STRATEGIES = ("xauusd_ew_v1", "xauusd_v1")


def _sanitized_openai_key(raw_key: str) -> str:
    key = raw_key.strip()
    if not key or key.startswith("replace_with_"):
        return ""
    return key


def _parse_optional_iso(raw: Any) -> datetime | None:
    if not raw:
        return None
    return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))


HEARTBEAT_KEEPALIVE_SECONDS = 15.0


def sync_market_data(
    *,
    client: MT5Client,
    api: WorkerApiClient,
    pubsub: SseEventPublisher | None,
    symbol: str,
    offset_seconds: int,
    throttler: QuoteThrottler,
    tracker: CandleSyncTracker,
    initial_candle_count: int = 10,
    on_progress: Callable[[], None] | None = None,
) -> datetime | None:
    """Sync live quote & newly closed candles; returns newest closed M3 (entry TF) candle_time."""
    quote = fetch_live_tick(client, symbol, offset_seconds)
    if quote is None:
        return None

    if pubsub is not None and throttler.should_publish(quote):
        try:
            pubsub.publish_quote(
                symbol=quote.symbol,
                bid=str(quote.bid),
                ask=str(quote.ask),
                spread=str(quote.spread),
                quote_time=quote.quote_time,
            )
        except Exception as exc:
            logger.warning(
                "Redis Pub/Sub quote publish skipped (Redis offline?)",
                extra={"extra_data": {"error": str(exc)}},
            )

    latest: dict[str, datetime] = {}
    for tf in SYNC_TIMEFRAMES:
        bars = fetch_closed_candles(
            client, symbol, tf, initial_candle_count, offset_seconds
        )
        if bars:
            latest[tf] = bars[-1].candle_time
        for bar in tracker.filter_unsynced(bars):
            api.push_market_snapshot(
                bar.to_snapshot_payload(
                    bid=quote.bid, ask=quote.ask, spread=quote.spread
                )
            )
            tracker.mark_synced(bar)
            if on_progress is not None:
                on_progress()

    return latest.get("M3") or latest.get("M5") or latest.get("M15")


def _build_strategy_from_row(
    row: dict[str, Any], price_digits: int
) -> BaseStrategy | None:
    name = str(row.get("name", ""))
    params = row.get("parameters") or {}
    if name in MULTI_SYMBOL_STRATEGIES:
        return build_multi_symbol_strategy(
            name,
            strategy_id=str(row["id"]),
            version=str(row.get("version", "1.0.0")),
            parameters=params,
            price_digits=price_digits,
        )
    if name == "xauusd_ew_v1":
        return XauusdElliottWaveV1Strategy(
            strategy_id=str(row["id"]),
            version=str(row.get("version", "2.0.0")),
            ema_fast=int(params.get("emaFast", 21)),
            ema_slow=int(params.get("emaSlow", 144)),
            rsi_period=int(params.get("rsiPeriod", 14)),
            atr_period=int(params.get("atrPeriod", 14)),
            zigzag_atr_mult=float(params.get("zigzagAtrMult", 1.5)),
            sl_atr_buffer_multiplier=float(params.get("slAtrBufferMultiplier", 0.75)),
            target_reward_risk=float(params.get("targetRewardRisk", 2.0)),
            min_smc_confluence=int(params.get("minSmcConfluence", 2)),
            min_anchor_divergences=int(params.get("minAnchorDivergences", 2)),
            enable_wave_3=bool(params.get("enableWave3", True)),
            enable_wave_5=bool(params.get("enableWave5", True)),
            enable_abc=bool(params.get("enableAbc", True)),
            price_digits=price_digits,
        )
    if name == "xauusd_v1":
        return XauusdV1Strategy(
            strategy_id=str(row["id"]),
            version=str(row.get("version", "1.0.0")),
            ema_fast=int(params.get("emaFast", 20)),
            ema_mid=int(params.get("emaMid", 50)),
            ema_slow=int(params.get("emaSlow", 200)),
            rsi_period=int(params.get("rsiPeriod", 14)),
            atr_period=int(params.get("atrPeriod", 14)),
            sl_atr_buffer_multiplier=float(params.get("slAtrBufferMultiplier", 0.5)),
            target_reward_risk=float(params.get("targetRewardRisk", 2.0)),
            price_digits=price_digits,
        )
    return None


def _select_strategy_rows(strategies: list[dict[str, Any]], symbol: str) -> list[dict[str, Any]]:
    """Active multi-symbol strategies (registry priority order) run on every symbol;
    legacy XAUUSD strategies run on Gold only when none of them is active."""
    active = [s for s in strategies if s.get("isActive")]
    multi = [s for s in active if s.get("name") in MULTI_SYMBOL_STRATEGIES]
    if multi:
        multi.sort(key=lambda s: MULTI_SYMBOL_STRATEGIES.index(str(s.get("name"))))
        return multi
    if resolve_instrument_profile(symbol).asset_class != "GOLD":
        return []
    legacy = [s for s in active if s.get("name") in LEGACY_GOLD_STRATEGIES]
    legacy.sort(key=lambda s: 0 if s.get("name") == "xauusd_ew_v1" else 1)
    return legacy


def run_multi_symbol_scan(
    *,
    client: MT5Client,
    api: WorkerApiClient,
    config: WorkerConfig,
    offset_seconds: int,
    symbols: list[str],
    scanned_dedup_keys: set[str],
    symbol_last_trade_at: dict[str, datetime],
    now_utc: datetime | None = None,
    notifier: TelegramNotifier | None = None,
    exit_tracker: IndicatorExitTracker | None = None,
) -> int:
    """Scan `symbols` on their newest closed M3 candle (M15 bias, M5 setup, M3 entry).

    Returns the number of proposals created in this cycle.
    """
    if not symbols:
        return 0
    runtime = api.get_runtime_state()
    if notifier is not None:
        notifier.state_flag(
            "killSwitch",
            bool(runtime.get("killSwitchActive")),
            on_text="🛑 <b>Kill switch ACTIVE</b> — new trades are blocked",
            off_text="✅ Kill switch released — trading resumed",
        )
        notifier.state_flag(
            "paused",
            bool(runtime.get("isPaused")),
            on_text="⏸️ <b>Trading paused</b>",
            off_text="▶️ Trading resumed",
        )
    if runtime.get("killSwitchActive") or runtime.get("isPaused"):
        return 0

    account_row = runtime.get("account") or {}
    broker_account_id = account_row.get("id")
    if not broker_account_id:
        return 0

    strategies = runtime.get("strategies") or []
    settings = runtime.get("settings") or {}
    session_cfg = settings.get("sessionWindows") or {}
    rollover_start = str(session_cfg.get("rolloverStartUtc", "21:00"))
    rollover_end = str(session_cfg.get("rolloverEndUtc", "22:00"))

    account = verify_account(client, config, require_trade_allowed=False)
    ai_fallback = str(settings.get("aiFallbackMode", config.ai_fallback_mode))
    analyzer = AiAnalyzer(
        api_key=_sanitized_openai_key(config.openai_api_key),
        model=config.openai_model,
        timeout_seconds=config.ai_timeout_seconds,
        fallback_mode=("SKIP" if ai_fallback == "SKIP" else "DETERMINISTIC_ONLY"),
    )

    traded = set(config.symbol_list) | set(symbols)
    all_positions = [
        p for p in (client.positions_get() or []) if str(getattr(p, "symbol", "")) in traded
    ]
    exposures = bot_exposures(all_positions, config.mt5_magic_number)
    daily_trades = int(runtime.get("dailyTradesCount", 0))
    by_symbol: dict[str, int] = {
        str(k): int(v) for k, v in (runtime.get("dailyTradesBySymbol") or {}).items()
    }
    open_count = len(all_positions)
    settings_cooldown = _parse_optional_iso(settings.get("cooldownUntil"))
    created_count = 0
    now = now_utc or datetime.now(UTC)

    for symbol in symbols:
        rows = _select_strategy_rows(strategies, symbol)
        if not rows:
            continue
        profile = resolve_instrument_profile(symbol)
        try:
            symbol_specs = verify_symbol(client, symbol)
        except SymbolVerificationError as exc:
            logger.warning(
                "Symbol unavailable for scanning — skipped",
                extra={"extra_data": {"symbol": symbol, "error": str(exc)}},
            )
            continue
        quote = fetch_live_tick(client, symbol_specs.symbol, offset_seconds)
        if quote is None:
            continue

        m15_bars = fetch_closed_candles(client, symbol, "M15", 260, offset_seconds)
        m5_bars = fetch_closed_candles(client, symbol, "M5", 200, offset_seconds)
        m3_bars = fetch_closed_candles(client, symbol, "M3", 120, offset_seconds)
        h1_bars = fetch_closed_candles(client, symbol, "H1", 220, offset_seconds)
        if not m15_bars:
            continue
        # Slow-EMA strategies need a long M5 history; fetch it only when one is active
        m5_history = (
            fetch_closed_candles(client, symbol, "M5", EMA_HISTORY_BARS, offset_seconds)
            if any(str(r.get("name")) in EXIT_RULE_STRATEGIES for r in rows)
            else []
        )

        cooldown_until = settings_cooldown
        last_trade = symbol_last_trade_at.get(symbol)
        if last_trade is not None and config.symbol_cooldown_minutes > 0:
            sym_cd = last_trade + timedelta(minutes=config.symbol_cooldown_minutes)
            if cooldown_until is None or sym_cd > cooldown_until:
                cooldown_until = sym_cd

        symbol_open = sum(1 for p in all_positions if str(getattr(p, "symbol", "")) == symbol)
        blocked = correlated_blocked_directions(symbol, exposures)

        for row in rows:
            strategy = _build_strategy_from_row(row, symbol_specs.digits)
            if strategy is None:
                continue
            try:
                created = run_market_scan(
                    client=client,
                    api=api,
                    strategy=strategy,
                    ai_analyzer=analyzer,
                    account=account,
                    broker_account_id=str(broker_account_id),
                    symbol_specs=symbol_specs,
                    quote=quote,
                    h1_bars=h1_bars,
                    m15_bars=m15_bars,
                    m5_bars=m5_bars,
                    m3_bars=m3_bars,
                    m5_history_bars=m5_history,
                    now_utc=now,
                    kill_switch_active=bool(runtime.get("killSwitchActive", False)),
                    is_paused=bool(runtime.get("isPaused", False)),
                    risk_percent=Decimal(str(settings.get("riskPercent", "0.25"))),
                    min_reward_risk=Decimal(str(settings.get("minRewardRisk", "2.00"))),
                    max_spread=effective_max_spread(
                        profile, Decimal(str(settings.get("maxSpread", "0.50")))
                    ),
                    max_deviation_points=effective_deviation_points(
                        profile,
                        int(settings.get("maxDeviationPoints", 30)),
                        symbol_specs.point,
                    ),
                    commission_per_lot=Decimal(str(settings.get("commissionPerLot", "0.00"))),
                    approval_expiry_seconds=int(settings.get("approvalExpirySeconds", 120)),
                    open_positions_count=open_count,
                    max_open_positions=int(settings.get("maxPositions", 1)),
                    symbol_open_positions_count=symbol_open,
                    symbol_daily_trades_count=by_symbol.get(symbol, 0),
                    max_trades_per_symbol=config.max_trades_per_symbol_per_day,
                    allowed_sessions=list(profile.allowed_sessions),
                    enforce_rollover=profile.enforce_rollover,
                    weekend_closed=profile.weekend_closed,
                    rollover_start_utc=rollover_start,
                    rollover_end_utc=rollover_end,
                    blocked_directions=blocked,
                    daily_trades_count=daily_trades,
                    max_daily_trades=int(settings.get("maxDailyTrades", 5)),
                    blackouts=parse_blackouts(runtime.get("blackouts") or []),
                    cooldown_until=cooldown_until,
                    existing_dedup_keys=scanned_dedup_keys,
                    daily_risk=_build_risk_snapshot(runtime.get("dailySnapshot")),
                    weekly_risk=_build_risk_snapshot(runtime.get("weeklySnapshot")),
                )
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 409:
                    logger.info(
                        "Proposal skipped by API conflict (duplicate dedupKey or max pending)",
                        extra={"extra_data": {"symbol": symbol, "detail": exc.response.text}},
                    )
                    continue
                raise

            if created and isinstance(created.get("proposal"), dict):
                proposal = created["proposal"]
                for key in (proposal.get("dedupKey"), created.get("poiKey")):
                    if key:
                        scanned_dedup_keys.add(str(key))
                symbol_last_trade_at[symbol] = now
                if exit_tracker is not None and strategy.name in EXIT_RULE_STRATEGIES:
                    # Its exit is an indicator rule: remember the trade for the exit job
                    exit_tracker.track(
                        proposal_id=str(proposal.get("id")),
                        strategy=strategy.name,
                        symbol=symbol,
                        direction=str(proposal.get("direction")),
                    )
                # Optimistically account for the new trade so later symbols in this
                # cycle respect the global/symbol limits and correlation guard.
                daily_trades += 1
                by_symbol[symbol] = by_symbol.get(symbol, 0) + 1
                open_count += 1
                exposures.append(
                    OpenExposure(symbol=symbol, direction=str(proposal.get("direction")))
                )
                created_count += 1
                if notifier is not None:
                    notifier.proposal_created(
                        symbol=symbol,
                        strategy=strategy.name,
                        proposal={**proposal, **(created.get("signal") or {})},
                    )
                logger.info(
                    "Multi-symbol scanner created proposal",
                    extra={
                        "extra_data": {
                            "symbol": symbol,
                            "strategy": strategy.name,
                            "proposalId": proposal.get("id"),
                            "status": proposal.get("status"),
                            "direction": proposal.get("direction"),
                            "m3CandleTime": (
                                m3_bars[-1].candle_time.isoformat() if m3_bars else None
                            ),
                        }
                    },
                )
                break  # one proposal per symbol per cycle

    logger.info(
        "Multi-symbol M3 scan completed",
        extra={
            "extra_data": {
                "symbols": symbols,
                "created": created_count,
                "dailyTrades": daily_trades,
            }
        },
    )
    return created_count


def sync_all_symbols(
    *,
    client: MT5Client,
    api: WorkerApiClient,
    pubsub: SseEventPublisher | None,
    symbols: list[str],
    offset_seconds: int,
    throttlers: dict[str, QuoteThrottler],
    tracker: CandleSyncTracker,
    initial_candle_count: int = 10,
    on_progress: Callable[[], None] | None = None,
) -> dict[str, datetime]:
    """Sync quotes & closed candles for every traded symbol; newest M3 time per symbol."""
    latest: dict[str, datetime] = {}
    for symbol in symbols:
        throttler = throttlers.setdefault(symbol, QuoteThrottler(min_interval_seconds=1.0))
        try:
            newest = sync_market_data(
                client=client,
                api=api,
                pubsub=pubsub,
                symbol=symbol,
                offset_seconds=offset_seconds,
                throttler=throttler,
                tracker=tracker,
                initial_candle_count=initial_candle_count,
                on_progress=on_progress,
            )
        except httpx.HTTPError as exc:
            logger.warning(
                "Market data sync failed for symbol",
                extra={"extra_data": {"symbol": symbol, "error": str(exc)}},
            )
            continue
        if newest is not None:
            latest[symbol] = newest
    return latest


def verify_tradable_symbols(client: MT5Client, config: WorkerConfig) -> list[str]:
    """Select & verify every configured symbol; unavailable extras are skipped (warned)."""
    ok: list[str] = []
    for symbol in config.symbol_list:
        try:
            verify_symbol(client, symbol)
            ok.append(symbol)
        except SymbolVerificationError as exc:
            if symbol == config.mt5_symbol:
                raise
            logger.warning(
                "Configured symbol unavailable on this MT5 account — skipped",
                extra={"extra_data": {"symbol": symbol, "error": str(exc)}},
            )
    return ok


def run_once(
    config: WorkerConfig,
    client: MT5Client,
    api: WorkerApiClient,
    pubsub: SseEventPublisher | None = None,
    throttlers: dict[str, QuoteThrottler] | None = None,
    tracker: CandleSyncTracker | None = None,
) -> tuple[str | None, int, dict[str, datetime], list[str]]:
    """Connect to MT5, verify account & symbols, sync market data, and send heartbeat."""
    client.ensure_connected()
    account = verify_account(client, config, require_trade_allowed=False)
    symbol_specs = verify_symbol(client, config.mt5_symbol)
    symbols = verify_tradable_symbols(client, config)
    offset_seconds = detect_live_server_offset(client, symbol_specs.symbol)

    sync_and_heartbeat(
        api=api,
        config=config,
        account=account,
        symbol_specs=symbol_specs,
        server_time_offset_seconds=offset_seconds,
    )
    logger.info(
        "Connected to Exness MT5 & synced heartbeat to Cloud API",
        extra={
            "extra_data": {
                "login": account.login,
                "mode": account.mode,
                "balance": str(account.balance),
                "symbol": symbol_specs.symbol,
            }
        },
    )

    # A cold start pushes ~120 candles one request at a time (~2-3 min). Keep the
    # heartbeat fresh meanwhile so the dashboard does not show the worker as stale.
    last_beat = time.monotonic()

    def _keepalive() -> None:
        nonlocal last_beat
        if time.monotonic() - last_beat < HEARTBEAT_KEEPALIVE_SECONDS:
            return
        last_beat = time.monotonic()
        try:
            api.send_heartbeat(
                build_heartbeat_payload(
                    worker_id="win-mt5-1",
                    account=account,
                    symbol=symbol_specs.symbol,
                    server_time_offset_seconds=offset_seconds,
                    mt5_connected=True,
                )
            )
        except httpx.HTTPError as exc:
            logger.warning(
                "Keep-alive heartbeat failed",
                extra={"extra_data": {"error": str(exc)}},
            )

    latest_by_symbol = sync_all_symbols(
        client=client,
        api=api,
        pubsub=pubsub,
        symbols=symbols,
        offset_seconds=offset_seconds,
        throttlers=throttlers if throttlers is not None else {},
        tracker=tracker or CandleSyncTracker(),
        on_progress=_keepalive,
    )

    # Refresh heartbeat after candle sync so cloud status never expires on cold start
    api.send_heartbeat(
        build_heartbeat_payload(
            worker_id="win-mt5-1",
            account=account,
            symbol=symbol_specs.symbol,
            server_time_offset_seconds=offset_seconds,
            mt5_connected=True,
        )
    )

    runtime = api.get_runtime_state()
    broker_account_id = (runtime.get("account") or {}).get("id")
    if broker_account_id:
        run_position_sync(
            client=client,
            api=api,
            config=config,
            broker_account_id=str(broker_account_id),
            server_offset_seconds=offset_seconds,
        )

    logger.info(
        "MT5 verification, account sync, and market snapshot sync succeeded",
        extra={
            "extra_data": {
                "login": account.login,
                "mode": account.mode,
                "accountType": account.account_type,
                "symbol": symbol_specs.symbol,
                "symbols": symbols,
                "fillingMode": symbol_specs.filling_mode,
                "serverTimeOffsetSeconds": offset_seconds,
            }
        },
    )
    return (
        str(broker_account_id) if broker_account_id else None,
        offset_seconds,
        latest_by_symbol,
        symbols,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Exness MT5 Trading Worker")
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run one verification/sync cycle and exit",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=1.0,
        help="Main poll interval in seconds (default: 1.0)",
    )
    args = parser.parse_args(argv)

    config = WorkerConfig()
    client = MT5Client(terminal_path=config.mt5_terminal_path)
    api = WorkerApiClient(
        base_url=config.worker_api_base_url,
        auth_token=config.worker_auth_token,
    )
    pubsub = SseEventPublisher(
        redis_url=config.redis_url,
        channel=config.redis_pubsub_channel,
    )
    locks = ExecutionLockManager(redis_url=config.redis_url)
    stream = TradingCommandStream(
        redis_url=config.redis_url,
        stream_name=config.redis_stream_commands,
    )
    throttlers: dict[str, QuoteThrottler] = {}
    tracker = CandleSyncTracker()
    notifier = build_notifier(config)
    close_watcher = ClosedPositionWatcher(
        magic=config.mt5_magic_number, symbols=config.symbol_list
    )

    stopping = False

    def _handle_signal(_signum: int, _frame: object) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    try:
        logger.info(
            "Starting Exness MT5 Trading Worker",
            extra={
                "extra_data": {
                    "apiBaseUrl": config.worker_api_base_url,
                    "symbol": config.mt5_symbol,
                    "symbols": config.symbol_list,
                    "mode": config.mt5_account_mode,
                }
            },
        )
        if args.once:
            run_once(config, client, api, pubsub, throttlers, tracker)
            return 0

        notifier.worker_started(
            symbols=config.symbol_list, mode=config.mt5_account_mode
        )

        try:
            stream.ensure_group()
        except Exception as exc:
            logger.warning(
                "Redis consumer group init failed at startup",
                extra={"extra_data": {"error": str(exc)}},
            )

        try:
            reconcile_stuck_states(client=client, api=api, config=config)
        except Exception as exc:
            logger.warning(
                "Startup stuck-state reconciliation warning",
                extra={"extra_data": {"error": str(exc)}},
            )

        last_full_sync = 0.0
        last_pos_sync = 0.0
        last_reconcile = time.monotonic()
        last_close_watch = 0.0
        last_scanned: dict[str, datetime] = {}
        symbol_last_trade_at: dict[str, datetime] = {}
        scanned_dedup_keys: set[str] = set()
        exit_tracker = IndicatorExitTracker()
        exit_checked: dict[int, datetime] = {}
        exit_attempts: dict[tuple[int, datetime], int] = {}
        broker_account_id: str | None = None
        offset_seconds = 0
        symbols: list[str] = [config.mt5_symbol]

        while not stopping:
            now = time.monotonic()
            try:
                latest_by_symbol: dict[str, datetime] = {}
                if now - last_full_sync >= 10.0:
                    broker_account_id, offset_seconds, latest_by_symbol, symbols = run_once(
                        config, client, api, pubsub, throttlers, tracker
                    )
                    run_proposal_expiry(api)
                    last_full_sync = time.monotonic()
                    last_pos_sync = last_full_sync
                else:
                    latest_by_symbol = sync_all_symbols(
                        client=client,
                        api=api,
                        pubsub=pubsub,
                        symbols=symbols,
                        offset_seconds=offset_seconds,
                        throttlers=throttlers,
                        tracker=tracker,
                        initial_candle_count=5,
                    )
                    if broker_account_id and (now - last_pos_sync >= 3.0):
                        run_position_sync(
                            client=client,
                            api=api,
                            config=config,
                            broker_account_id=broker_account_id,
                            server_offset_seconds=offset_seconds,
                        )
                        last_pos_sync = now

                # Rule-based exits (Ema-21-144, Ema-20-Low-High) run BEFORE the scan, so a trade
                # closed on this M5 candle frees the symbol for a reverse entry right away
                if broker_account_id:
                    try:
                        run_indicator_exits(
                            client=client,
                            api=api,
                            config=config,
                            locks=locks,
                            tracker=exit_tracker,
                            offset_seconds=offset_seconds,
                            checked=exit_checked,
                            attempts=exit_attempts,
                        )
                    except Exception as exc:
                        logger.warning(
                            "Indicator exit job error",
                            extra={"extra_data": {"error": str(exc)}},
                        )

                # Scan each symbol once per newly closed M3 candle
                due = [
                    sym
                    for sym, t in latest_by_symbol.items()
                    if sym not in last_scanned or t > last_scanned[sym]
                ]
                if broker_account_id and due:
                    run_multi_symbol_scan(
                        client=client,
                        api=api,
                        config=config,
                        offset_seconds=offset_seconds,
                        symbols=due,
                        scanned_dedup_keys=scanned_dedup_keys,
                        symbol_last_trade_at=symbol_last_trade_at,
                        notifier=notifier,
                        exit_tracker=exit_tracker,
                    )
                    for sym in due:
                        last_scanned[sym] = latest_by_symbol[sym]

                # Process EXECUTE_PROPOSAL & CLOSE_POSITION commands from Redis Streams
                try:
                    outcomes = process_pending_commands(
                        stream=stream,
                        client=client,
                        api=api,
                        locks=locks,
                        config=config,
                        block_ms=250,
                        notifier=notifier,
                    )
                    for outcome in outcomes:
                        logger.info(
                            "Processed trading command",
                            extra={"extra_data": outcome.model_dump()},
                        )
                except Exception as exc:
                    logger.warning(
                        "Command consumer poll error",
                        extra={"extra_data": {"error": str(exc)}},
                    )

                if notifier.enabled and broker_account_id and (
                    now - last_close_watch >= 3.0
                ):
                    last_close_watch = now
                    try:
                        for closed in close_watcher.poll(client):
                            notifier.position_closed(closed)
                    except Exception as exc:
                        logger.warning(
                            "Closed-position watcher error",
                            extra={"extra_data": {"error": str(exc)}},
                        )

                if now - last_reconcile >= 45.0:
                    reconcile_stuck_states(client=client, api=api, config=config)
                    last_reconcile = now

            except (
                MT5ConnectionError,
                AccountVerificationError,
                SymbolVerificationError,
            ) as exc:
                logger.error(
                    "MT5 verification failed (fail-closed)",
                    extra={"extra_data": {"error": str(exc)}},
                )
                notifier.error("mt5", f"MT5 verification failed: {exc}")
                try:
                    api.send_heartbeat(
                        build_heartbeat_payload(
                            worker_id="win-mt5-1",
                            account=None,
                            symbol=config.mt5_symbol,
                            server_time_offset_seconds=None,
                            mt5_connected=False,
                        )
                    )
                    api.send_event(
                        severity="ERROR",
                        message=f"MT5 verification failed: {exc}",
                        metadata={"symbol": config.mt5_symbol},
                    )
                except Exception:
                    logger.exception("Failed to report MT5 error to internal API")
            except Exception as exc:
                logger.exception("Unexpected error in worker loop")
                notifier.error(
                    f"loop:{type(exc).__name__}",
                    f"Unexpected error in worker loop: {type(exc).__name__}",
                )

            time.sleep(max(0.25, args.poll_interval))
        return 0
    finally:
        if not args.once:
            notifier.worker_stopped()
        notifier.close()
        client.shutdown()
        stream.close()
        locks.close()
        pubsub.close()
        api.close()


if __name__ == "__main__":
    sys.exit(main())
