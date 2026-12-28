"""Closed-candle market scan job: strategy -> deterministic risk -> AI -> API proposal."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from app.ai.client import AiAnalyzer
from app.api_client import WorkerApiClient
from app.market.features import BlackoutWindowSpec
from app.mt5.account import VerifiedAccount
from app.mt5.client import MT5Client
from app.mt5.market_data import CandleBar, LiveQuote
from app.mt5.symbols import VerifiedSymbolSpecs
from app.risk.limits import RiskSnapshotState
from app.risk.validator import PreTradeRiskContext, validate_pre_trade
from app.strategy.base import BaseStrategy
from app.strategy.signal import StrategyContext


def run_market_scan(
    *,
    client: MT5Client,
    api: WorkerApiClient,
    strategy: BaseStrategy,
    ai_analyzer: AiAnalyzer,
    account: VerifiedAccount,
    broker_account_id: str,
    symbol_specs: VerifiedSymbolSpecs,
    quote: LiveQuote,
    h1_bars: list[CandleBar],
    m15_bars: list[CandleBar],
    now_utc: datetime,
    m5_bars: list[CandleBar] | None = None,
    m3_bars: list[CandleBar] | None = None,
    m5_history_bars: list[CandleBar] | None = None,
    kill_switch_active: bool = False,
    is_paused: bool = False,
    risk_percent: Decimal = Decimal("0.25"),
    min_reward_risk: Decimal = Decimal("2.00"),
    max_spread: Decimal = Decimal("0.50"),
    commission_per_lot: Decimal = Decimal("0.00"),
    approval_expiry_seconds: int = 120,
    max_deviation_points: int = 30,
    open_positions_count: int = 0,
    max_open_positions: int = 1,
    symbol_open_positions_count: int = 0,
    symbol_daily_trades_count: int = 0,
    max_trades_per_symbol: int | None = None,
    allowed_sessions: list[str] | None = None,
    enforce_rollover: bool = True,
    weekend_closed: bool = True,
    rollover_start_utc: str = "21:00",
    rollover_end_utc: str = "22:00",
    blocked_directions: set[str] | None = None,
    daily_trades_count: int = 0,
    max_daily_trades: int = 5,
    pending_proposals_count: int = 0,
    blackouts: list[BlackoutWindowSpec] | None = None,
    cooldown_until: datetime | None = None,
    existing_dedup_keys: set[str] | None = None,
    daily_risk: RiskSnapshotState | None = None,
    weekly_risk: RiskSnapshotState | None = None,
) -> dict[str, Any] | None:
    """Evaluate closed candles and submit a validated proposal if all gates pass."""
    if kill_switch_active or is_paused:
        return None

    strat_ctx = StrategyContext(
        symbol=symbol_specs.symbol,
        h1_bars=h1_bars,
        m15_bars=m15_bars,
        m5_bars=m5_bars or [],
        m3_bars=m3_bars or [],
        m5_history_bars=m5_history_bars or [],
        current_bid=quote.bid,
        current_ask=quote.ask,
        max_spread=max_spread,
        now_utc=now_utc,
        blackouts=blackouts or [],
        rollover_start_utc=rollover_start_utc,
        rollover_end_utc=rollover_end_utc,
        enforce_rollover=enforce_rollover,
        weekend_closed=weekend_closed,
        cooldown_until=cooldown_until,
        existing_dedup_keys=existing_dedup_keys or set(),
    )
    if allowed_sessions is not None:
        strat_ctx.allowed_sessions = list(allowed_sessions)
    candidate = strategy.evaluate(strat_ctx)
    if candidate is None:
        return None

    if blocked_directions and candidate.direction in blocked_directions:
        api.send_event(
            severity="INFO",
            message=(
                f"{candidate.symbol} {candidate.direction} skipped: correlated instrument "
                "already holds the same direction"
            ),
            metadata={"dedupKey": candidate.dedup_key, "symbol": candidate.symbol},
        )
        return None

    risk_ctx = PreTradeRiskContext(
        account=account,
        symbol_specs=symbol_specs,
        quote=quote,
        direction=candidate.direction,
        entry_reference=candidate.entry_reference,
        stop_loss=candidate.stop_loss,
        take_profit=candidate.take_profit,
        now_utc=now_utc,
        kill_switch_active=kill_switch_active,
        is_paused=is_paused,
        risk_percent=risk_percent,
        min_reward_risk=min_reward_risk,
        max_spread=max_spread,
        max_deviation_points=max_deviation_points,
        commission_per_lot=commission_per_lot,
        rollover_start_utc=rollover_start_utc,
        rollover_end_utc=rollover_end_utc,
        open_positions_count=open_positions_count,
        max_open_positions=max_open_positions,
        symbol_open_positions_count=symbol_open_positions_count,
        symbol_daily_trades_count=symbol_daily_trades_count,
        max_trades_per_symbol=max_trades_per_symbol,
        weekend_closed=weekend_closed,
        enforce_rollover=enforce_rollover,
        daily_trades_count=daily_trades_count,
        max_daily_trades=max_daily_trades,
        pending_proposals_count=pending_proposals_count,
        blackouts=blackouts or [],
        daily_risk=daily_risk,
        weekly_risk=weekly_risk,
    )
    risk_result = validate_pre_trade(client, risk_ctx)
    if not risk_result.approved:
        api.send_event(
            severity="INFO",
            message=(
                f"{candidate.symbol} {candidate.direction} candidate rejected by risk engine: "
                f"{', '.join(risk_result.rejection_codes)}"
            ),
            metadata={
                "dedupKey": candidate.dedup_key,
                "symbol": candidate.symbol,
                "reasons": risk_result.rejection_reasons,
            },
        )
        return None

    ai_outcome = ai_analyzer.analyze_candidate(
        candidate=candidate,
        risk_result=risk_result,
        account_currency=account.account_currency,
    )
    if not ai_outcome.should_create_proposal or ai_outcome.target_proposal_status is None:
        api.send_event(
            severity="WARN",
            message=f"Proposal skipped due to AI fallback policy: {ai_outcome.error_message}",
            metadata={"dedupKey": candidate.dedup_key},
        )
        return None

    expires_at = now_utc.astimezone(UTC) + timedelta(seconds=approval_expiry_seconds)
    payload: dict[str, Any] = {
        "dedupKey": candidate.dedup_key,
        "brokerAccountId": broker_account_id,
        "strategyId": candidate.strategy_id,
        "symbol": candidate.symbol,
        "timeframe": candidate.timeframe,
        "direction": candidate.direction,
        "entry": str(candidate.entry_reference),
        "stopLoss": str(candidate.stop_loss),
        "takeProfit": str(candidate.take_profit),
        "volume": str(risk_result.volume),
        "riskAmount": str(risk_result.estimated_total_loss),
        "riskPercent": str(risk_result.estimated_loss_percent),
        "rewardRisk": str(risk_result.reward_risk),
        "estimatedMargin": (
            str(risk_result.estimated_margin)
            if risk_result.estimated_margin is not None
            else None
        ),
        "spreadAtProposal": str(quote.spread),
        "rationale": ai_outcome.rationale,
        "aiStatus": ai_outcome.ai_status,
        "aiModel": ai_outcome.ai_model,
        "aiPromptVersion": ai_outcome.ai_prompt_version,
        "aiLatencyMs": ai_outcome.ai_latency_ms,
        "aiTokensUsed": ai_outcome.ai_tokens_used,
        "aiRawResponse": ai_outcome.ai_raw_response,
        "status": ai_outcome.target_proposal_status,
        "expiresAt": expires_at.isoformat().replace("+00:00", "Z"),
    }
    result = api.create_proposal(payload)
    poi_key = candidate.indicators.get("setupKey") or candidate.indicators.get("poiKey")
    if isinstance(result, dict):
        if poi_key:
            result["poiKey"] = str(poi_key)
        result["signal"] = {
            "direction": candidate.direction,
            "timeframe": candidate.timeframe,
            "entry": payload["entry"],
            "stopLoss": payload["stopLoss"],
            "takeProfit": payload["takeProfit"],
            "volume": payload["volume"],
            "riskReward": payload["rewardRisk"],
            "grade": candidate.indicators.get("grade"),
            "status": payload["status"],
        }
    return result
