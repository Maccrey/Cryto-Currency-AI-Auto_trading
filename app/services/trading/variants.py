"""Demo rule variants (A – R) with market-state-aware policies.

18-variant simultaneous shadow portfolio testing system.

Variant overview
-----------------
A  안정형    – 기본 신호 + 장세 민감 배수 + 전환 감지, 균형 추적
B  추세형    – 상승장·전환 구간에서만 진입 크기 확대, 익절 폭 넓힘
C  방어형    – 하락장 노출 최소화, 박스권 하단·전환 구간 소량 진입
D  돌파확인형 – 돌파/전환 확인 시에만 진입, 추세 장기 보유
E  박스저점형 – 박스권 하단 반등, 상단 접근 시 빠른 청산
F  자본보전형 – 강한 신호·전환 구간 소량 진입, 낙폭 억제 최우선
G  스캘핑형  – 매우 짧은 익절/손절, 강한 신호에만 소량 고빈도 진입
H  모멘텀형  – 최강 상승 모멘텀 + 압력 공격 진입, 높은 TP 목표
I  분할매수형 – 하락 지속 시 분할 진입, 반등 구간 분할 청산
J  역추세형  – 과매도(box 하단) 반등 특화, 빠른 손절 + 중간 TP
K  변동성형  – 변동성 급등 구간 소량 진입, 빠른 손절 보호
L  하이브리드형– B(추세) + C(방어) 혼합, 장세별 비중 자동 조절
M  돌파추격형 – 상승장 강력 모멘텀 확인 시 빠르게 진입, 단기 추세 극대화
N  역변동성형 – 변동성+박스권 극단 영역 단기 역추세 반등 진입
O  공격추세형 – 상승 확정 시 최대 비중 공격적 진입, 하락 전환 시 강력 청산
P  추세장기형 – 넓은 손절선으로 큰 상승 추세를 길게 보유하여 복리 수익 극대화
Q  변동적응형 – 단기 변동성에 따라 TP/SL을 실시간 조율, 불필요한 청산 방지
R  반등돌파형 – 하락세 진정 및 상승 반전 초입에 공격 진입, 큰 반등 수익 포착

Shared mechanisms
------------------
1. Transition detection (bear→bull / bull→bear) integrated across all variants.
2. Dynamic box range (100-200 tick history) preferred over static single-tick range.
3. Forced sell on bull→bear confirmation; take-profit threshold lowered immediately.
4. Global volatility penalty applied on top of per-variant logic.
5. Bear-to-bull boost (×1.35) stacked on per-variant buy multiplier when confirmed.
6. Rule changes require positive realized profit; non-profitable candidates never
   become active leaders and Turtle variants remain simulation-only.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from math import floor
from typing import Iterable

from app.services.execution.costs import estimated_execution_drag
from app.services.execution.rules import UpbitOrderRules
from app.services.market.box_range import BOX_MIN_NET_PROFIT_PCT
from app.services.portfolio.sync import PortfolioState
from app.services.trading.decision import TradeDecisionResult
from app.services.trading.market_transition import MarketTransitionDetector, TransitionState


@dataclass(frozen=True)
class DemoRuleVariant:
    key: str
    label: str
    description: str
    buy_multiplier: float
    sell_multiplier: float
    take_profit_pct: float
    stop_loss_pct: float

    def to_payload(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class DemoRuleVariantPolicy:
    buy_multiplier: float
    sell_multiplier: float
    take_profit_pct: float
    stop_loss_pct: float
    entry_allowed: bool
    action_reason: str
    market_state: str
    market_pressure: float
    box_position: float | None
    # Transition metadata
    bear_to_bull_score: float
    bull_to_bear_score: float
    transition_buy_boost: float
    forced_sell: bool


@dataclass
class ShadowPortfolio:
    cash_balance: float
    asset_balance: float
    avg_buy_price: float
    realized_pnl: float = 0.0
    trade_count: int = 0
    win_count: int = 0
    stop_loss_count: int = 0
    loss_count: int = 0
    gross_profit: float = 0.0
    gross_loss: float = 0.0
    peak_equity: float | None = None
    max_drawdown_pct: float = 0.0
    last_action: str = "hold"
    # ── 연속 손절 쿨다운 ─────────────────────────────────────────────────
    consecutive_stop_loss_count: int = 0   # 연속 손절 횟수 (수익 발생 시 리셋)
    cooling_off_ticks_remaining: int = 0   # 남은 쿨다운 틱 수
    holding_ticks: int = 0                 # 초단타 최대 보유 시간 관리
    completed_cycle_count: int = 0
    cycle_returns: list[float] | None = None
    cycle_start_cash: float | None = None
    cycle_realized_pnl: float = 0.0
    cycle_had_stop_loss: bool = False
    stop_price: float | None = None


class DemoRuleVariantShadowTester:
    """Run diversified rule candidates on the same tick stream without touching real orders.

    Key additions:
    - Embeds a ``MarketTransitionDetector`` shared across all variants so
      transition signals are consistent.
    - Provides ``_resolve_box_position()`` which prefers the dynamic box range
      over the legacy static range.
    - All per-variant policies respect transition state for entry boosts and
      forced exits.
    """

    MIN_PROMOTION_TRADES = 5
    MAX_PROMOTION_STOP_LOSS_RATE = 0.40
    # 업비트 기본 수수료 0.05%를 매수·매도 모두 반영한 뒤에도 남는 목표치다.
    SCALPING_MIN_NET_TARGET_PCT = 0.0014
    SCALPING_MAX_TAKE_PROFIT_PCT = 0.0045
    SCALPING_MAX_STOP_LOSS_PCT = 0.0030
    SCALPING_MAX_HOLD_TICKS = 40  # 3초 주기 기준 약 2분
    DONCHIAN_KEYS = frozenset({"S", "T", "U", "V", "W", "X"})
    DONCHIAN_TIMEFRAMES = {"S": 5 * 60, "T": 15 * 60, "U": 30 * 60, "V": 60 * 60, "W": 2 * 60 * 60, "X": 4 * 60 * 60}
    DONCHIAN_TIMEFRAME_LABELS = {"S": "5분봉", "T": "15분봉", "U": "30분봉", "V": "1시간봉", "W": "2시간봉", "X": "4시간봉"}
    MIN_RULE_SELECTION_CYCLES = 3

    # Bear-to-bull confirmed → buy multiplier is boosted by this factor
    BEAR_TO_BULL_BUY_BOOST = 1.35
    # Bull-to-bear confirmed → sell multiplier is boosted by this factor
    BULL_TO_BEAR_SELL_BOOST = 1.80

    # 연속 손절 쿨다운: 연속 N회 손절 시 이 틱 수만큼 신규 매수를 차단
    CONSECUTIVE_STOP_LOSS_COOLDOWN_TRIGGER = 2   # 2회 연속 손절 시 쿨다운 발동
    CONSECUTIVE_STOP_LOSS_COOLDOWN_TICKS = 60    # 약 3분(3초 간격) 쿨다운

    DEFAULT_VARIANTS = (
        DemoRuleVariant(
            key="A",
            label="룰 A 초단타 안정형",
            description="수수료를 넘는 짧은 목표 수익만 추구하고 2분 이내 청산합니다.",
            buy_multiplier=1.0,
            sell_multiplier=1.0,
            take_profit_pct=0.0028,
            stop_loss_pct=0.0020,
        ),
        DemoRuleVariant(
            key="B",
            label="룰 B 초단타 추세형",
            description="상승 모멘텀이 확인된 짧은 구간만 거래하고 빠르게 이익을 실현합니다.",
            buy_multiplier=1.85,
            sell_multiplier=0.45,
            take_profit_pct=0.0038,
            stop_loss_pct=0.0024,
        ),
        DemoRuleVariant(
            key="C",
            label="룰 C 초단타 방어형",
            description="하락장 노출을 빠르게 줄이고 박스권 하단(40%이하)과 전환 구간에서만 작게 진입합니다.",
            buy_multiplier=0.38,
            sell_multiplier=2.0,
            take_profit_pct=0.0025,
            stop_loss_pct=0.0016,
        ),
        DemoRuleVariant(
            key="D",
            label="룰 D 초단타 돌파확인형",
            description="전환 확인 또는 상승장 돌파가 모멘텀과 호가로 확인될 때만 진입하고 추세를 길게 보유합니다.",
            buy_multiplier=1.25,
            sell_multiplier=0.7,
            take_profit_pct=0.0036,
            stop_loss_pct=0.0022,
        ),
        DemoRuleVariant(
            key="E",
            label="룰 E 초단타 박스저점형",
            description="박스권 하단(38%이하) 반등 또는 전환 구간을 거래하고 상단 접근 시 빠르게 청산합니다.",
            buy_multiplier=0.72,
            sell_multiplier=1.7,
            take_profit_pct=0.0026,
            stop_loss_pct=0.0018,
        ),
        DemoRuleVariant(
            key="F",
            label="룰 F 초단타 자본보전형",
            description="강한 상승 신호·전환 구간에서만 작게 진입해 손절 빈도와 낙폭 억제를 우선합니다.",
            buy_multiplier=0.32,
            sell_multiplier=2.2,
            take_profit_pct=0.0030,
            stop_loss_pct=0.0017,
        ),
        DemoRuleVariant(
            key="G",
            label="룰 G 스캘핑형",
            description="중간 이상 신호에 소량 진입하고 수수료를 충분히 넘는 익절선·타이트 손절로 누적 소폭 수익을 노립니다.",
            buy_multiplier=0.70,   # 0.55→0.70: 중간 신호에도 진입 가능하도록 상향
            sell_multiplier=1.50,
            take_profit_pct=0.0025,
            stop_loss_pct=0.0015,
        ),
        DemoRuleVariant(
            key="H",
            label="룰 H 초단타 모멘텀형",
            description="최강 상승 모멘텀과 시장 압력이 동시에 높을 때 공격적으로 진입해 큰 추세 수익을 추구합니다.",
            buy_multiplier=2.20,
            sell_multiplier=0.35,
            take_profit_pct=0.0042,
            stop_loss_pct=0.0026,
        ),
        DemoRuleVariant(
            key="I",
            label="룰 I 초단타 분할형",
            description="하락 지속 구간에서 분할 진입하고 반등·전환 시 분할 청산해 평균 단가를 낮춥니다.",
            buy_multiplier=0.65,
            sell_multiplier=1.35,
            take_profit_pct=0.0029,
            stop_loss_pct=0.0020,
        ),
        DemoRuleVariant(
            key="J",
            label="룰 J 초단타 반등형",
            description="과매도 박스 하단에서 강한 반등을 노리고 빠른 손절로 리스크를 제한합니다.",
            buy_multiplier=0.90,
            sell_multiplier=1.80,
            take_profit_pct=0.0031,
            stop_loss_pct=0.0020,
        ),
        DemoRuleVariant(
            key="K",
            label="룰 K 초단타 변동성형",
            description="변동성 급등 구간에서 소량 역방향 진입 후 매우 타이트한 손절 보호로 수익을 추구합니다.",
            buy_multiplier=0.48,
            sell_multiplier=1.95,
            take_profit_pct=0.0034,
            stop_loss_pct=0.0022,
        ),
        DemoRuleVariant(
            key="L",
            label="룰 L 초단타 하이브리드형",
            description="추세형(B)과 방어형(C)을 장세별로 자동 혼합해 상황에 따라 비중을 조절합니다.",
            buy_multiplier=1.10,
            sell_multiplier=1.15,
            take_profit_pct=0.0032,
            stop_loss_pct=0.0021,
        ),
        DemoRuleVariant(
            key="M",
            label="룰 M 초단타 돌파형",
            description="상승장 강력 모멘텀 확인 시 빠르게 진입하여 단기 상승 추세 수익을 극대화합니다.",
            buy_multiplier=1.50,
            sell_multiplier=0.80,
            take_profit_pct=0.0039,
            stop_loss_pct=0.0025,
        ),
        DemoRuleVariant(
            key="N",
            label="룰 N 초단타 역변동성형",
            description="변동성이 높고 가격이 박스권 극단 영역에 도달했을 때 단기 역추세 반등을 노립니다.",
            buy_multiplier=0.60,
            sell_multiplier=1.50,
            take_profit_pct=0.0028,
            stop_loss_pct=0.0019,
        ),
        DemoRuleVariant(
            key="O",
            label="룰 O 초단타 공격추세형",
            description="상승 확정 구간에서 가중치를 대폭 늘려 진입하고, 하락 전환 시 강력하게 빠져나옵니다.",
            buy_multiplier=2.00,
            sell_multiplier=0.40,
            take_profit_pct=0.0044,
            stop_loss_pct=0.0028,
        ),
        DemoRuleVariant(
            key="P",
            label="룰 P 초단타 고강도형",
            description="상승 흐름을 넓은 손절선으로 견디며 큰 폭의 추세 이익을 길게 확보합니다.",
            buy_multiplier=2.20,
            sell_multiplier=0.30,
            take_profit_pct=0.0045,
            stop_loss_pct=0.0030,
        ),
        DemoRuleVariant(
            key="Q",
            label="룰 Q 초단타 변동적응형",
            description="변동성 크기에 조율해 무리한 손절을 피하고 유연하게 진입 단가를 유지합니다.",
            buy_multiplier=0.85,
            sell_multiplier=1.20,
            take_profit_pct=0.0035,
            stop_loss_pct=0.0023,
        ),
        DemoRuleVariant(
            key="R",
            label="룰 R 초단타 반등돌파형",
            description="하락세 진정 및 상승 반전 확정 초입에 강하게 진입해 큰 반등을 취합니다.",
            buy_multiplier=1.70,
            sell_multiplier=0.55,
            take_profit_pct=0.0037,
            stop_loss_pct=0.0023,
        ),
        DemoRuleVariant(key="Y", label="룰 Y 저비용 초단타", description="수수료를 넘는 짧은 목표와 빠른 청산으로 잦은 소액 거래를 비교합니다.", buy_multiplier=0.65, sell_multiplier=1.8, take_profit_pct=0.0023, stop_loss_pct=0.0014),
        DemoRuleVariant(key="Z", label="룰 Z 추세 눌림목", description="상승 추세 안의 약한 눌림과 재상승 신호에 진입하고 추세가 꺾이면 청산합니다.", buy_multiplier=0.9, sell_multiplier=1.15, take_profit_pct=0.0034, stop_loss_pct=0.0019),
        DemoRuleVariant(key="AA", label="룰 AA 저낙폭 방어형", description="장세 전환 확인과 강한 신호를 요구하고 작은 목표·짧은 손절로 낙폭을 제한합니다.", buy_multiplier=0.45, sell_multiplier=2.0, take_profit_pct=0.0025, stop_loss_pct=0.0013),
        DemoRuleVariant(key="AB", label="룰 AB 모멘텀 확인형", description="상승 흐름과 강한 모멘텀이 동시에 확인될 때 참여해 신호 품질을 우선합니다.", buy_multiplier=1.1, sell_multiplier=0.9, take_profit_pct=0.0038, stop_loss_pct=0.0021),
        DemoRuleVariant(key="AC", label="룰 AC 변동성 축소형", description="변동성이 커지면 주문을 줄이고 안정된 구간에서 수수료 여유를 둔 짧은 거래를 비교합니다.", buy_multiplier=0.7, sell_multiplier=1.45, take_profit_pct=0.0028, stop_loss_pct=0.0016),
        DemoRuleVariant(key="AD", label="룰 AD 균형 손익비형", description="전환·추세 신호를 확인하고 손절 대비 넓은 목표 수익으로 손익비를 높입니다.", buy_multiplier=0.8, sell_multiplier=1.25, take_profit_pct=0.0036, stop_loss_pct=0.0018),
        # Independent multi-timeframe simulations; these are never promotion candidates.
        DemoRuleVariant(key="S", label="터틀/돈치안 S (5분봉)", description="5분봉 20개 고가 돌파 매수 · 10개 저가 이탈 매도", buy_multiplier=0.55, sell_multiplier=1.0, take_profit_pct=0.0060, stop_loss_pct=0.0030),
        DemoRuleVariant(key="T", label="터틀/돈치안 T (15분봉)", description="15분봉 20개 고가 돌파 매수 · 10개 저가 이탈 매도", buy_multiplier=0.50, sell_multiplier=1.0, take_profit_pct=0.0080, stop_loss_pct=0.0040),
        DemoRuleVariant(key="U", label="터틀/돈치안 U (30분봉)", description="30분봉 20개 고가 돌파 매수 · 10개 저가 이탈 매도", buy_multiplier=0.45, sell_multiplier=1.0, take_profit_pct=0.0120, stop_loss_pct=0.0050),
        DemoRuleVariant(key="V", label="터틀/돈치안 V (1시간봉)", description="1시간봉 20개 고가 돌파 매수 · 10개 저가 이탈 매도", buy_multiplier=0.40, sell_multiplier=1.0, take_profit_pct=0.0100, stop_loss_pct=0.0040),
        DemoRuleVariant(key="W", label="터틀/돈치안 W (2시간봉)", description="2시간봉 20개 고가 돌파 매수 · 10개 저가 이탈 매도", buy_multiplier=0.35, sell_multiplier=1.0, take_profit_pct=0.0150, stop_loss_pct=0.0060),
        DemoRuleVariant(key="X", label="터틀/돈치안 X (4시간봉)", description="4시간봉 20개 고가 돌파 매수 · 10개 저가 이탈 매도", buy_multiplier=0.30, sell_multiplier=1.0, take_profit_pct=0.0180, stop_loss_pct=0.0070),
    )

    def __init__(
        self,
        *,
        variants: Iterable[DemoRuleVariant] | None = None,
        trading_fee_rate: float = 0.0005,
        spread_bps: float = 0.0,
        slippage_bps: float = 0.0,
        order_rules: UpbitOrderRules | None = None,
        transition_detector: MarketTransitionDetector | None = None,
    ) -> None:
        self._variants = tuple(variants or self.DEFAULT_VARIANTS)
        self._trading_fee_rate = trading_fee_rate
        self._execution_drag = estimated_execution_drag(
            spread_bps=spread_bps, slippage_bps=slippage_bps,
        )
        self._order_rules = order_rules or UpbitOrderRules()
        self._portfolios: dict[str, ShadowPortfolio] = {}
        self._initial_equity: float | None = None
        self._applied_variant_key: str | None = None
        self._transition_detector = transition_detector or MarketTransitionDetector()
        self._price_history: list[float] = []
        self._donchian_candles: dict[str, list[dict[str, float | int]]] = {key: [] for key in self.DONCHIAN_KEYS}
        self._active_donchian_candle: dict[str, dict[str, float | int] | None] = {key: None for key in self.DONCHIAN_KEYS}
        self._donchian_candle_closed_this_tick: set[str] = set()
        self._equity_history: dict[str, list[float]] = {}
        self._action_history: dict[str, list[str]] = {}

    # ──────────────────────────────────────────────────────────────────────────
    # Public API
    # ──────────────────────────────────────────────────────────────────────────

    def evaluate(
        self,
        *,
        decision: TradeDecisionResult,
        current_price: float,
        portfolio: PortfolioState,
        recorded_at: str | None = None,
    ) -> dict[str, object]:
        if current_price <= 0:
            return self._empty_report()
        self._ensure_started(portfolio=portfolio, current_price=current_price)
        self._price_history.append(float(current_price))
        if len(self._price_history) > 500:
            del self._price_history[:-500]
        self._donchian_candle_closed_this_tick = self._update_donchian_candles(
            price=float(current_price),
            recorded_at=recorded_at,
        )

        # Evaluate transition state once for all variants
        transition = self._transition_detector.evaluate(
            decision.features,
            current_price=current_price,
            current_market_state=decision.regime.market_state,
        )

        results = [
            self._evaluate_variant(
                variant=variant,
                decision=decision,
                current_price=current_price,
                transition=transition,
                allow_trade=(variant.key not in self.DONCHIAN_KEYS or variant.key in self._donchian_candle_closed_this_tick),
            )
            for variant in self._variants
        ]
        active_results = [item for item in results if item["variant_key"] not in self.DONCHIAN_KEYS]
        cycle_counts = [int(item.get("completed_cycle_count") or 0) for item in active_results]
        eligible_cycle_counts = [count for count in cycle_counts if count >= self.MIN_RULE_SELECTION_CYCLES]
        comparable_cycle_count = self.MIN_RULE_SELECTION_CYCLES if eligible_cycle_counts else 0
        for item in active_results:
            returns = item.get("cycle_returns") or []
            if comparable_cycle_count > 0 and len(returns) >= comparable_cycle_count:
                comparable_returns = returns[-comparable_cycle_count:]
                item["comparison_cycle_count"] = comparable_cycle_count
                item["comparison_profit_rate"] = round(
                    sum(float(value) for value in comparable_returns) / comparable_cycle_count,
                    6,
                )
            else:
                item["comparison_cycle_count"] = 0
                item["comparison_profit_rate"] = 0.0
        candidate = max(active_results, key=self._candidate_score)
        promotable = [item for item in active_results if self._promotion_eligible(item)]
        leader = max(promotable, key=self._leader_score, default=None)
        previous_applied = next(
            (item for item in results if item["variant_key"] == self._applied_variant_key),
            None,
        )
        leader_key = None if leader is None else str(leader["variant_key"])
        selection_changed = self._applied_variant_key != leader_key
        self._applied_variant_key = leader_key
        leader_label = None if leader is None else leader["variant_label"]
        selection_type = "performance_promotion" if selection_changed and leader is not None else None
        _report = {
            "leader_key": leader_key,
            "leader_label": leader_label,
            "leader_reason": (
                self._leader_reason(leader)
                if leader is not None
                else self._no_positive_leader_reason(candidate, previous_applied)
            ),
            "candidate_leader_key": candidate["variant_key"],
            "candidate_leader_label": candidate["variant_label"],
            "candidate_leader_profit_rate": candidate["profit_rate"],
            "promotion_eligible": leader is not None,
            "selection_changed": selection_changed,
            "selection_type": selection_type,
            "is_fallback_leader": False,
            "previous_variant_key": (
                None if previous_applied is None else previous_applied["variant_key"]
            ),
            "previous_variant_label": (
                None if previous_applied is None else previous_applied["variant_label"]
            ),
            "previous_variant_profit_rate": (
                None if previous_applied is None else previous_applied["profit_rate"]
            ),
            "applied_variant_key": leader_key,
            "applied_variant_label": leader_label,
            "applied_variant_profit_rate": (
                None if leader is None else leader["profit_rate"]
            ),
            "market_state": candidate["market_state"],
            "market_state_label": candidate["market_state_label"],
            "bear_to_bull_score": transition.bear_to_bull_score,
            "bull_to_bear_score": transition.bull_to_bear_score,
            "bear_to_bull_confirmed": transition.bear_to_bull_confirmed,
            "bull_to_bear_confirmed": transition.bull_to_bear_confirmed,
            "dynamic_box_low": transition.dynamic_box_low,
            "dynamic_box_high": transition.dynamic_box_high,
            "dynamic_box_position": transition.dynamic_box_position,
            "results": results,
            "price_curve": self._normalized_price_history(),
            "current_price": float(current_price),
            "donchian_timeframe": "5m/15m/30m/1h/2h/4h",
            "donchian_candle_count": {key: len(value) for key, value in self._donchian_candles.items()},
            "comparable_cycle_count": comparable_cycle_count,
        }
        self._last_report = _report  # 일일 요약 등 외부 접근용 캐시
        return _report

    def _normalized_price_history(self) -> list[float]:
        prices = self._price_history[-500:]
        if not prices or prices[0] <= 0:
            return []
        base = prices[0]
        return [round((price - base) / base, 6) for price in prices]

    def reset(self) -> None:
        self._portfolios.clear()
        self._initial_equity = None
        self._applied_variant_key = None
        self._transition_detector.reset()
        self._price_history.clear()
        self._donchian_candles = {key: [] for key in self.DONCHIAN_KEYS}
        self._active_donchian_candle = {key: None for key in self.DONCHIAN_KEYS}
        self._donchian_candle_closed_this_tick = set()
        self._equity_history.clear()
        self._action_history.clear()
        self._last_report = None

    def reset_shadow_results(self) -> None:
        """Reset active rule comparisons while preserving Turtle simulations."""
        for key in list(self._portfolios):
            if key in self.DONCHIAN_KEYS:
                continue
            self._portfolios.pop(key, None)
            self._equity_history.pop(key, None)
            self._action_history.pop(key, None)
        self._applied_variant_key = None
        self._transition_detector.reset()
        self._last_report = None

    def seed_price_history(
        self, prices: Iterable[float | tuple[float, str] | tuple[float, str, float | None, float | None]],
    ) -> None:
        """Warm tick and six timeframe channel histories without simulating trades."""
        if self._price_history:
            return
        rows: list[tuple[float, str | None, float, float]] = []
        for item in prices:
            if isinstance(item, tuple):
                price, recorded_at = item[0], item[1]
                high = item[2] if len(item) > 2 else None
                low = item[3] if len(item) > 3 else None
            else:
                price, recorded_at, high, low = item, None, None, None
            if float(price) > 0:
                rows.append((
                    float(price), recorded_at,
                    float(high) if high is not None and float(high) > 0 else float(price),
                    float(low) if low is not None and float(low) > 0 else float(price),
                ))
        valid_prices = [price for price, _, _, _ in rows]
        if valid_prices:
            self._price_history = valid_prices[-500:]
        timed_rows = [row for row in rows if row[1]]
        for key, seconds in self.DONCHIAN_TIMEFRAMES.items():
            grouped: dict[int, dict[str, float]] = {}
            for price, stamp, high, low in timed_rows:
                try:
                    timestamp = datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
                except (TypeError, ValueError):
                    continue
                bucket = self._donchian_bucket(timestamp, seconds)
                candle = grouped.setdefault(bucket, {"high": high, "low": low, "close": price})
                candle["high"] = max(candle["high"], high)
                candle["low"] = min(candle["low"], low)
                candle["close"] = price
            buckets = sorted(grouped)
            # An hourly seed cannot stand in for consecutive five-minute bars.
            for index in range(len(buckets) - 1, 0, -1):
                if buckets[index] != buckets[index - 1] + 1:
                    buckets = buckets[index:]
                    break
            if len(buckets) > 1:
                self._donchian_candles[key] = [{"bucket": bucket, **grouped[bucket]} for bucket in buckets[:-1]][-100:]
            if buckets:
                active_bucket = buckets[-1]
                self._active_donchian_candle[key] = {"bucket": active_bucket, **grouped[active_bucket]}

    def apply_selected_variant(
        self,
        *,
        decision: TradeDecisionResult,
        current_price: float,
        available_cash: float = 1_000_000.0,
    ) -> TradeDecisionResult:
        variant = next(
            (item for item in self._variants if item.key == self._applied_variant_key),
            None,
        )
        if variant is None or current_price <= 0:
            return decision

        # Re-evaluate transition for real-time apply (uses cached state)
        transition = self._transition_detector.evaluate(
            decision.features,
            current_price=current_price,
            current_market_state=decision.regime.market_state,
        )
        policy = self._market_sensitive_policy(
            variant=variant,
            decision=decision,
            current_price=current_price,
            transition=transition,
        )
        if not policy.entry_allowed or policy.buy_multiplier <= 0:
            return replace(
                decision,
                selected_variant_key=variant.key,
                selected_variant_stop_loss_pct=policy.stop_loss_pct,
                sizing=replace(
                    decision.sizing,
                    allowed=False,
                    buy_ratio=0.0,
                    buy_amount=0.0,
                    buy_quantity=0.0,
                    blocked_reason="RULE_VARIANT_ENTRY_BLOCK",
                ),
            )
        sizing = decision.sizing
        if not sizing.allowed or sizing.buy_amount <= 0:
            return decision
        
        # 룰 배수를 적용한 매수 금액 계산 후 가용 현금(수수료 감안)으로 캡핑
        raw_buy_amount = sizing.buy_amount * policy.buy_multiplier
        # Sizing already imposed the cash reserve and stop-loss risk budget.
        # A shadow winner cannot enlarge an approved order past that budget.
        max_allowed = min(sizing.buy_amount, available_cash / (1 + self._trading_fee_rate))
        buy_amount = min(round(min(raw_buy_amount, max_allowed), 1), max_allowed)
        if buy_amount < self._order_rules.min_order_amount_krw:
            return replace(
                decision,
                selected_variant_key=variant.key,
                sizing=replace(sizing, allowed=False, buy_amount=0.0, buy_quantity=0.0,
                               buy_ratio=0.0, blocked_reason="MIN_ORDER_AMOUNT"),
            )

        buy_ratio = round(sizing.buy_ratio * buy_amount / sizing.buy_amount, 3)
        return replace(
            decision,
            selected_variant_key=variant.key,
            selected_variant_stop_loss_pct=policy.stop_loss_pct,
            sizing=replace(
                sizing,
                buy_ratio=buy_ratio,
                buy_amount=buy_amount,
                buy_quantity=round(buy_amount / current_price, 4),
            ),
        )

    # ──────────────────────────────────────────────────────────────────────────
    # Internal helpers
    # ──────────────────────────────────────────────────────────────────────────

    def _ensure_started(self, *, portfolio: PortfolioState, current_price: float) -> None:
        initial_equity = round(portfolio.cash_balance + portfolio.asset_balance * self._liquidation_price(current_price), 2)
        if self._initial_equity is None:
            self._initial_equity = max(initial_equity, 1.0)
        for variant in self._variants:
            shadow = self._portfolios.setdefault(
                variant.key,
                ShadowPortfolio(
                    cash_balance=initial_equity,
                    asset_balance=0.0,
                    avg_buy_price=0.0,
                    peak_equity=initial_equity,
                ),
            )
            if shadow.asset_balance > 0 and shadow.cycle_start_cash is None:
                shadow.cycle_start_cash = shadow.cash_balance + (shadow.asset_balance * shadow.avg_buy_price)
            if shadow.cycle_returns is None:
                shadow.cycle_returns = []

    def _update_donchian_candles(self, *, price: float, recorded_at: str | None) -> set[str]:
        stamp = recorded_at or datetime.now(timezone.utc).isoformat()
        try:
            timestamp = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
        except (TypeError, ValueError):
            timestamp = datetime.now(timezone.utc).timestamp()
        closed_keys: set[str] = set()
        for key, seconds in self.DONCHIAN_TIMEFRAMES.items():
            bucket = self._donchian_bucket(timestamp, seconds)
            active = self._active_donchian_candle[key]
            if active is None:
                self._active_donchian_candle[key] = {"bucket": bucket, "high": price, "low": price, "close": price}
                continue
            active_bucket = int(active["bucket"])
            if bucket < active_bucket:
                continue
            if bucket == active_bucket:
                active["high"] = max(float(active["high"]), price)
                active["low"] = min(float(active["low"]), price)
                active["close"] = price
                continue
            self._active_donchian_candle[key] = {"bucket": bucket, "high": price, "low": price, "close": price}
            if bucket > active_bucket + 1:
                self._donchian_candles[key].clear()
                continue
            self._donchian_candles[key].append(active)
            self._donchian_candles[key] = self._donchian_candles[key][-100:]
            closed_keys.add(key)
        return closed_keys

    @classmethod
    def _donchian_bucket(cls, timestamp: float, candle_seconds: int) -> int:
        # Align candle boundaries to Korea Standard Time midnight.
        kst_offset_seconds = 9 * 60 * 60
        return int((timestamp + kst_offset_seconds) // candle_seconds)

    def _evaluate_variant(
        self,
        *,
        variant: DemoRuleVariant,
        decision: TradeDecisionResult,
        current_price: float,
        transition: TransitionState,
        allow_trade: bool = True,
    ) -> dict[str, object]:
        shadow = self._portfolios[variant.key]
        policy = self._market_sensitive_policy(
            variant=variant,
            decision=decision,
            current_price=current_price,
            transition=transition,
            allow_trade=allow_trade,
        )
        action = "hold"
        stop_loss_triggered_this_tick = False
        if not allow_trade:
            pass
        elif shadow.asset_balance > 0:
            shadow.holding_ticks += 1
            stop_loss_triggered_this_tick = self._stop_triggered(shadow, policy, current_price)
            action = self._maybe_shadow_sell(
                shadow=shadow,
                policy=policy,
                decision=decision,
                current_price=current_price,
            )
            stop_loss_triggered_this_tick = (
                action == "sell" and stop_loss_triggered_this_tick
            )
        elif decision.sizing.allowed or (variant.key in self.DONCHIAN_KEYS and allow_trade and policy.entry_allowed):
            simulated_decision = decision
            if variant.key in self.DONCHIAN_KEYS and not decision.sizing.allowed:
                base_amount = max(float(self._initial_equity or 0.0) * 0.10, self._order_rules.min_order_amount_krw)
                simulated_decision = replace(
                    decision,
                    sizing=replace(decision.sizing, allowed=True, buy_amount=base_amount),
                )
            action = self._maybe_shadow_buy(
                shadow=shadow,
                policy=policy,
                decision=simulated_decision,
                current_price=current_price,
            )
        shadow.last_action = action
        liquidation_price = self._liquidation_price(current_price)
        equity = shadow.cash_balance + shadow.asset_balance * liquidation_price
        self._update_drawdown(shadow=shadow, equity=equity)
        cycle_returns = list(shadow.cycle_returns or [])
        profit_rate = (
            sum(cycle_returns) / len(cycle_returns)
            if cycle_returns else 0.0
        )
        open_return_rate = (
            (liquidation_price - shadow.avg_buy_price) / shadow.avg_buy_price
            if shadow.asset_balance > 0 and shadow.avg_buy_price > 0 else 0.0
        )
        curve = self._equity_history.setdefault(variant.key, [])
        curve.append(round(profit_rate, 6))
        if len(curve) > 500:
            del curve[:-500]
        actions = self._action_history.setdefault(variant.key, [])
        actions.append(action)
        if len(actions) > 500:
            del actions[:-500]
        win_rate = None if shadow.trade_count <= 0 else shadow.win_count / shadow.trade_count
        profit_factor = (
            999.0
            if shadow.gross_profit > 0 and shadow.gross_loss <= 0
            else None if shadow.gross_loss <= 0 else shadow.gross_profit / shadow.gross_loss
        )
        stop_loss_rate = None if shadow.trade_count <= 0 else shadow.stop_loss_count / shadow.trade_count
        return {
            "variant_key": variant.key,
            "variant_label": variant.label,
            "description": variant.description,
            "profit_rate": round(profit_rate, 6),
            "comparison_profit_rate": round(profit_rate, 6),
            "comparison_cycle_count": len(cycle_returns),
            "open_return_rate": round(open_return_rate, 6),
            "cycle_returns": cycle_returns[-100:],
            "completed_cycle_count": shadow.completed_cycle_count,
            "equity_curve": list(self._equity_history.get(variant.key, [])),
            "action_curve": list(self._action_history.get(variant.key, [])),
            "equity": round(equity, 2),
            "cash_balance": round(shadow.cash_balance, 2),
            "asset_balance": round(shadow.asset_balance, 8),
            "avg_buy_price": round(shadow.avg_buy_price, 8),
            "realized_pnl": round(shadow.realized_pnl, 2),
            "trade_count": shadow.trade_count,
            "stop_loss_count": shadow.stop_loss_count,
            "loss_count": shadow.loss_count,
            "win_rate": None if win_rate is None else round(win_rate, 4),
            "profit_factor": None if profit_factor is None else round(profit_factor, 4),
            "stop_loss_rate": None if stop_loss_rate is None else round(stop_loss_rate, 4),
            "promotion_eligible": False,
            "max_drawdown_pct": round(shadow.max_drawdown_pct, 6),
            "last_action": action,
            "holding_ticks": shadow.holding_ticks,
            "action_reason": policy.action_reason,
            "entry_allowed_by_variant": policy.entry_allowed,
            "data_ready": not policy.action_reason.endswith("_data_waiting"),
            "timeframe": self.DONCHIAN_TIMEFRAME_LABELS.get(variant.key),
            "data_count": min(max(len(self._donchian_candles.get(variant.key, [])), 0), 20),
            "data_required": 20 if variant.key in self.DONCHIAN_KEYS else None,
            "market_state": policy.market_state,
            "market_state_label": decision.regime.market_state_label,
            "market_pressure": policy.market_pressure,
            "box_position": policy.box_position,
            "buy_multiplier": variant.buy_multiplier,
            "sell_multiplier": variant.sell_multiplier,
            "take_profit_pct": variant.take_profit_pct,
            "stop_loss_pct": variant.stop_loss_pct,
            "effective_buy_multiplier": policy.buy_multiplier,
            "effective_sell_multiplier": policy.sell_multiplier,
            "effective_take_profit_pct": policy.take_profit_pct,
            "effective_stop_loss_pct": policy.stop_loss_pct,
            "bear_to_bull_score": policy.bear_to_bull_score,
            "bull_to_bear_score": policy.bull_to_bear_score,
            "transition_buy_boost": policy.transition_buy_boost,
            "forced_sell": policy.forced_sell,
            "stop_loss_triggered_this_tick": stop_loss_triggered_this_tick,
        }

    # ──────────────────────────────────────────────────────────────────────────
    # Market-sensitive policy computation (all rule logic lives here)
    # ──────────────────────────────────────────────────────────────────────────

    def _market_sensitive_policy(
        self,
        *,
        variant: DemoRuleVariant,
        decision: TradeDecisionResult,
        current_price: float,
        transition: TransitionState,
        allow_trade: bool = True,
    ) -> DemoRuleVariantPolicy:
        market_state = decision.regime.market_state if decision.regime.market_state in {"bull", "bear", "box"} else "box"
        market_pressure = self._market_pressure(decision)
        # Prefer dynamic box position (history-based) over static single-tick range
        box_position = self._resolve_box_position(
            decision=decision,
            current_price=current_price,
            transition=transition,
        )
        buy_multiplier = variant.buy_multiplier
        sell_multiplier = variant.sell_multiplier
        take_profit_pct = variant.take_profit_pct
        stop_loss_pct = variant.stop_loss_pct
        entry_allowed = True
        action_reason = f"{market_state}_neutral"
        b2b = transition.bear_to_bull_score
        bu2be = transition.bull_to_bear_score
        b2b_confirmed = transition.bear_to_bull_confirmed
        bu2be_confirmed = transition.bull_to_bear_confirmed
        forced_sell = False

        if variant.key in self.DONCHIAN_KEYS:
            period = 20
            # The just-closed candle is already appended. Its close cannot
            # break a channel containing its own high or low.
            candles = self._donchian_candles[variant.key]
            closed_candle = candles[-1] if allow_trade and candles else None
            prior = candles[-period - 1:-1] if closed_candle is not None else candles[-period:]
            prior_highs = [float(item["high"]) for item in prior]
            prior_lows = [float(item["low"]) for item in prior]
            breakout = (
                closed_candle is not None and len(prior) == period
                and float(closed_candle["close"]) > max(prior_highs)
            )
            exit_window = prior_lows[-10:]
            forced_sell = (
                closed_candle is not None and len(exit_window) == 10
                and float(closed_candle["close"]) < min(exit_window)
            )
            entry_allowed = breakout
            buy_multiplier = (
                variant.buy_multiplier * (0.5 if market_state == "bear" else 1.0)
                if entry_allowed else 0.0
            )
            if len(candles) < period:
                action_reason = f"donchian_{self.DONCHIAN_TIMEFRAME_LABELS[variant.key]}_20_10_data_waiting"
            elif not allow_trade:
                action_reason = f"donchian_{self.DONCHIAN_TIMEFRAME_LABELS[variant.key]}_waiting_candle"
            else:
                action_reason = f"donchian_{self.DONCHIAN_TIMEFRAME_LABELS[variant.key]}_20_10_breakout" if entry_allowed else f"donchian_{self.DONCHIAN_TIMEFRAME_LABELS[variant.key]}_20_10_waiting"

        # ── Forced sell flag: apply to all variants when bull→bear is confirmed ─
        if variant.key not in {"S", "T", "U", "V", "W", "X"}:
            forced_sell = forced_sell or (bu2be_confirmed and market_state in {"bull", "box"})

        # ── Transition buy boost (shared across variants) ──────────────────────
        # Applied *after* per-variant logic so it stacks on top
        transition_buy_boost = 1.0
        if b2b_confirmed and market_state in {"bear", "box"}:
            transition_buy_boost = self.BEAR_TO_BULL_BUY_BOOST
        elif b2b >= 0.40 and market_state == "box":
            # Partial boost when score is approaching threshold
            transition_buy_boost = 1.0 + (b2b - 0.40) * 1.0  # linear 1.0→1.60

        # ════════════════════════════════════════════════════════════════════════
        # Rule A – Balanced tracker (improved)
        # ════════════════════════════════════════════════════════════════════════
        if variant.key == "A":
            if market_state == "bull":
                buy_multiplier *= 1.0 + (max(market_pressure, 0.0) * 0.30)
                sell_multiplier *= 0.85
                take_profit_pct *= 1.15
                stop_loss_pct *= 1.05
                action_reason = "bull_balance_boost"
            elif market_state == "bear":
                if b2b_confirmed:
                    # Bear→bull transition confirmed: enter cautiously
                    buy_multiplier *= 0.65
                    sell_multiplier *= 1.10
                    take_profit_pct *= 0.90
                    stop_loss_pct *= 0.80
                    entry_allowed = True
                    action_reason = "bear_to_bull_transition_entry"
                else:
                    buy_multiplier *= 0.30
                    sell_multiplier *= 1.70
                    take_profit_pct *= 0.70
                    stop_loss_pct *= 0.65
                    # 강화: 전환 확정(b2b_confirmed) 없이는 bear 진입 완전 차단
                    # 이전: b2b >= 0.45 (기대만으로 진입) → 손절 반복 원인
                    entry_allowed = False
                    action_reason = "bear_balance_defense"
            else:  # box
                # Loosened lower-zone threshold: 50% (was 45%)
                lower_zone = box_position is None or box_position <= 0.50
                mid_zone = box_position is not None and 0.50 < box_position <= 0.68
                buy_multiplier *= (0.90 if lower_zone else (0.55 if mid_zone else 0.38))
                sell_multiplier *= 1.08
                take_profit_pct *= 0.92
                stop_loss_pct *= 0.88
                entry_allowed = lower_zone or mid_zone
                action_reason = (
                    "box_lower_balance" if lower_zone
                    else ("box_mid_balance" if mid_zone else "box_upper_entry_block")
                )

        # ════════════════════════════════════════════════════════════════════════
        # Rule B – Trend follower (improved)
        # ════════════════════════════════════════════════════════════════════════
        elif variant.key == "B":
            if market_state == "bull":
                buy_multiplier *= 1.30 + (max(market_pressure, 0.0) * 0.48)
                sell_multiplier *= 0.50
                take_profit_pct *= 1.38 + (max(market_pressure, 0.0) * 0.30)
                stop_loss_pct *= 1.20
                action_reason = "bull_trend_expansion"
            elif b2b_confirmed:
                # Bear-to-bull confirmed: enter on transition even in bear/box
                buy_multiplier *= 1.05 + (b2b - 0.60) * 0.80
                sell_multiplier *= 0.70
                take_profit_pct *= 1.10
                stop_loss_pct *= 1.10
                entry_allowed = True
                action_reason = "bear_to_bull_trend_entry"
            else:
                entry_allowed = False
                buy_multiplier = 0.0
                sell_multiplier *= 2.20 if market_state == "bear" else 1.55
                take_profit_pct *= 0.60 if market_state == "bear" else 0.78
                stop_loss_pct *= 0.55 if market_state == "bear" else 0.76
                action_reason = f"{market_state}_trend_entry_block"

        # ════════════════════════════════════════════════════════════════════════
        # Rule C – Defensive (improved)
        # ════════════════════════════════════════════════════════════════════════
        elif variant.key == "C":
            if market_state == "bear":
                if b2b_confirmed:
                    # Cautious entry at transition
                    entry_allowed = True
                    buy_multiplier *= 0.48
                    sell_multiplier *= 1.40
                    take_profit_pct *= 0.80
                    stop_loss_pct *= 0.65
                    action_reason = "bear_to_bull_defensive_entry"
                else:
                    entry_allowed = False
                    buy_multiplier = 0.0
                    sell_multiplier *= 2.40
                    take_profit_pct *= 0.58
                    stop_loss_pct *= 0.55
                    action_reason = "bear_defensive_exit"
            elif market_state == "box":
                # Loosened lower-zone: 40% (was 30%)
                lower_zone = box_position is not None and box_position <= 0.40
                transition_zone = b2b_confirmed and box_position is not None and box_position <= 0.55
                entry_allowed = lower_zone or transition_zone
                buy_multiplier *= (0.78 if lower_zone else (0.55 if transition_zone else 0.0))
                sell_multiplier *= (1.45 if lower_zone else (1.70 if transition_zone else 2.10))
                take_profit_pct *= 0.75
                stop_loss_pct *= 0.72
                action_reason = (
                    "box_low_defensive_entry" if lower_zone
                    else ("box_transition_entry" if transition_zone else "box_mid_high_entry_block")
                )
            else:  # bull
                buy_multiplier *= 0.45 + (max(market_pressure, 0.0) * 0.08)
                sell_multiplier *= 1.32
                take_profit_pct *= 0.85
                stop_loss_pct *= 0.74
                action_reason = "bull_defensive_participation"

        # ════════════════════════════════════════════════════════════════════════
        # Rule D – Breakout confirmation (improved)
        # ════════════════════════════════════════════════════════════════════════
        elif variant.key == "D":
            confirmed_breakout = (
                market_state == "bull"
                and market_pressure >= 0.18  # relaxed from 0.20
                and decision.signal.level in {"medium", "strong", "very_strong"}
            )
            # 상승장이 이미 확인된 뒤의 짧은 눌림은 직전 30초 수익률·호가가
            # 잠시 음수여도 발생한다. 기존에는 이 구간을 모두 돌파 실패로
            # 처리해, medium 신호의 재진입을 장시간 막았다. 약한 눌림(-5%p
            # 이하의 pressure)까지만 소액 진입을 허용하고, 약세/무신호에는
            # 기존 차단을 유지한다.
            bull_pullback_entry = (
                market_state == "bull"
                and decision.signal.level == "medium"
                and market_pressure >= -0.05
                and decision.features.traded_value_multiple >= 0.98
            )
            transition_breakout = b2b_confirmed and decision.signal.level in {"medium", "strong", "very_strong"}
            box_bottom_entry = (
                market_state == "box"
                and box_position is not None
                and box_position <= 0.35
                and market_pressure >= 0.05
                and decision.signal.level != "weak"
            )
            entry_allowed = confirmed_breakout or bull_pullback_entry or transition_breakout or box_bottom_entry
            if confirmed_breakout:
                buy_multiplier *= 1.0 + max(market_pressure, 0.0) * 0.38
                sell_multiplier *= 0.70
                take_profit_pct *= 1.20
                stop_loss_pct *= 0.92
                action_reason = "bull_breakout_confirmed"
            elif bull_pullback_entry:
                buy_multiplier *= 0.58
                sell_multiplier *= 1.20
                take_profit_pct *= 0.86
                stop_loss_pct *= 0.76
                action_reason = "bull_pullback_medium_entry"
            elif transition_breakout:
                buy_multiplier *= 0.88 + (b2b - 0.60) * 0.60
                sell_multiplier *= 0.85
                take_profit_pct *= 1.05
                stop_loss_pct *= 1.00
                action_reason = "transition_breakout_entry"
            elif box_bottom_entry:
                buy_multiplier *= 0.72
                sell_multiplier *= 1.30
                take_profit_pct *= 0.88
                stop_loss_pct *= 0.90
                action_reason = "box_bottom_momentum_entry"
            else:
                buy_multiplier = 0.0
                sell_multiplier *= 1.85
                take_profit_pct *= 0.75
                stop_loss_pct *= 0.90
                action_reason = "breakout_confirmation_required"

        # ════════════════════════════════════════════════════════════════════════
        # Rule E – Box low range (improved)
        # ════════════════════════════════════════════════════════════════════════
        elif variant.key == "E":
            # Loosened lower-zone: 38% (was 25%)
            lower_zone = market_state == "box" and box_position is not None and box_position <= 0.38
            rebound_confirmed = market_pressure >= -0.08 and decision.signal.level != "weak"
            transition_entry = b2b_confirmed and box_position is not None and box_position <= 0.55
            entry_allowed = (lower_zone and rebound_confirmed) or transition_entry
            if lower_zone and rebound_confirmed:
                buy_multiplier *= 0.88
                sell_multiplier *= 1.32
                take_profit_pct *= 0.92
                stop_loss_pct *= 0.84
                action_reason = "box_low_rebound_confirmed"
            elif transition_entry:
                buy_multiplier *= 0.70
                sell_multiplier *= 1.20
                take_profit_pct *= 1.00
                stop_loss_pct *= 0.90
                action_reason = "box_transition_rebound_entry"
            else:
                buy_multiplier = 0.0
                sell_multiplier *= 1.60
                action_reason = "box_low_confirmation_required"

        # ════════════════════════════════════════════════════════════════════════
        # Rule F – Capital preservation (improved)
        # ════════════════════════════════════════════════════════════════════════
        elif variant.key == "F":
            capital_preservation_entry = (
                market_state == "bull"
                and market_pressure >= 0.08  # relaxed from 0.10
                and decision.signal.level in {"strong", "very_strong"}
            )
            transition_entry = (
                b2b_confirmed
                and decision.signal.level in {"medium", "strong", "very_strong"}
                and market_pressure >= -0.05
            )
            box_low_entry = (
                market_state == "box"
                and box_position is not None
                and box_position <= 0.32
                and decision.signal.level in {"medium", "strong", "very_strong"}
            )
            entry_allowed = capital_preservation_entry or transition_entry or box_low_entry
            if capital_preservation_entry:
                buy_multiplier *= 0.78
                sell_multiplier *= 1.22
                take_profit_pct *= 0.94
                stop_loss_pct *= 0.78
                action_reason = "capital_preservation_entry"
            elif transition_entry:
                buy_multiplier *= 0.55 + (b2b - 0.60) * 0.50
                sell_multiplier *= 1.10
                take_profit_pct *= 0.88
                stop_loss_pct *= 0.80
                action_reason = "capital_preservation_transition_entry"
            elif box_low_entry:
                buy_multiplier *= 0.48
                sell_multiplier *= 1.45
                take_profit_pct *= 0.85
                stop_loss_pct *= 0.78
                action_reason = "capital_preservation_box_low_entry"
            else:
                buy_multiplier = 0.0
                sell_multiplier *= 1.30
                action_reason = "capital_preservation_hold"

        # ════════════════════════════════════════════════════════════════════════
        # Rule G – Scalping (고빈도 소량, 빠른 익절/손절)
        # ════════════════════════════════════════════════════════════════════════
        elif variant.key == "G":
            strong_signal = decision.signal.level in {"strong", "very_strong"}
            medium_signal = decision.signal.level == "medium"
            bull_scalp = market_state == "bull" and strong_signal and market_pressure >= 0.10
            box_scalp = (
                market_state == "box"
                and box_position is not None
                and box_position <= 0.45
                and (strong_signal or (medium_signal and market_pressure >= 0.08))
            )
            transition_scalp = b2b_confirmed and strong_signal
            entry_allowed = bull_scalp or box_scalp or transition_scalp
            if bull_scalp:
                buy_multiplier *= 0.92
                sell_multiplier *= 1.10
                take_profit_pct *= 0.88  # 빠른 익절
                stop_loss_pct *= 0.82
                action_reason = "scalp_bull_entry"
            elif box_scalp:
                buy_multiplier *= 0.80
                sell_multiplier *= 1.25
                take_profit_pct *= 0.85
                stop_loss_pct *= 0.78
                action_reason = "scalp_box_entry"
            elif transition_scalp:
                buy_multiplier *= 0.85
                sell_multiplier *= 1.15
                take_profit_pct *= 0.90
                stop_loss_pct *= 0.80
                action_reason = "scalp_transition_entry"
            else:
                buy_multiplier = 0.0
                sell_multiplier *= 1.40
                action_reason = "scalp_no_signal"

        # ════════════════════════════════════════════════════════════════════════
        # Rule H – Momentum (최강 모멘텀 공격 추종)
        # ════════════════════════════════════════════════════════════════════════
        elif variant.key == "H":
            high_pressure = market_pressure >= 0.22
            very_strong = decision.signal.level == "very_strong"
            strong_bull = market_state == "bull" and decision.signal.level in {"strong", "very_strong"}
            momentum_entry = strong_bull and high_pressure
            transition_momentum = b2b_confirmed and very_strong and market_pressure >= 0.15
            entry_allowed = momentum_entry or transition_momentum
            if momentum_entry:
                # 압력·신호 강도에 비례한 공격적 배수
                pressure_boost = 1.0 + max(market_pressure - 0.22, 0.0) * 1.80
                buy_multiplier *= 1.30 * pressure_boost
                sell_multiplier *= 0.45
                take_profit_pct *= 1.50 + max(market_pressure - 0.22, 0.0) * 0.80
                stop_loss_pct *= 1.30
                action_reason = "momentum_bull_surge"
            elif transition_momentum:
                boost = 1.0 + (b2b - 0.60) * 1.20
                buy_multiplier *= boost
                sell_multiplier *= 0.55
                take_profit_pct *= 1.30
                stop_loss_pct *= 1.20
                action_reason = "momentum_transition_surge"
            else:
                entry_allowed = False
                buy_multiplier = 0.0
                sell_multiplier *= 2.50 if market_state == "bear" else 1.80
                take_profit_pct *= 0.55
                stop_loss_pct *= 0.60
                action_reason = f"{market_state}_momentum_hold"

        # ════════════════════════════════════════════════════════════════════════
        # Rule I – Scaling-in (분할매수, 반등 분할청산)
        # ════════════════════════════════════════════════════════════════════════
        elif variant.key == "I":
            # 하락 지속 구간 진입: bear or box 하단
            bear_scale = market_state == "bear" and b2b >= 0.30 and decision.signal.level != "weak"
            box_scale = (
                market_state == "box"
                and box_position is not None
                and box_position <= 0.48
                and market_pressure >= -0.10
                and decision.signal.level != "weak"
            )
            transition_scale = b2b_confirmed and box_position is not None and box_position <= 0.60
            entry_allowed = bear_scale or box_scale or transition_scale
            if bear_scale:
                buy_multiplier *= 0.75  # 분할 소량
                sell_multiplier *= 1.20
                take_profit_pct *= 0.88
                stop_loss_pct *= 0.85
                action_reason = "scale_in_bear"
            elif box_scale:
                buy_multiplier *= 0.85
                sell_multiplier *= 1.28
                take_profit_pct *= 0.92
                stop_loss_pct *= 0.88
                action_reason = "scale_in_box"
            elif transition_scale:
                buy_multiplier *= 0.90
                sell_multiplier *= 1.15
                take_profit_pct *= 1.00
                stop_loss_pct *= 0.92
                action_reason = "scale_in_transition"
            else:
                buy_multiplier = 0.0
                sell_multiplier *= 1.50
                action_reason = "scale_in_hold"

        # ════════════════════════════════════════════════════════════════════════
        # Rule J – Counter-trend (역추세, 과매도 반등 특화)
        # ════════════════════════════════════════════════════════════════════════
        elif variant.key == "J":
            oversold_bounce = (
                box_position is not None
                and box_position <= 0.28
                and market_pressure >= -0.05
                and decision.signal.level in {"medium", "strong", "very_strong"}
            )
            bear_reversal = (
                market_state == "bear"
                and b2b >= 0.50
                and decision.signal.level in {"medium", "strong", "very_strong"}
            )
            entry_allowed = oversold_bounce or bear_reversal or b2b_confirmed
            if oversold_bounce:
                buy_multiplier *= 1.05
                sell_multiplier *= 1.55
                take_profit_pct *= 0.95  # 중간 TP
                stop_loss_pct *= 0.72  # 빠른 손절
                action_reason = "counter_oversold_bounce"
            elif bear_reversal:
                buy_multiplier *= 0.85
                sell_multiplier *= 1.45
                take_profit_pct *= 0.90
                stop_loss_pct *= 0.78
                action_reason = "counter_bear_reversal"
            elif b2b_confirmed:
                buy_multiplier *= 0.78
                sell_multiplier *= 1.30
                take_profit_pct *= 0.88
                stop_loss_pct *= 0.80
                action_reason = "counter_transition_entry"
            else:
                buy_multiplier = 0.0
                sell_multiplier *= 1.60
                action_reason = "counter_trend_hold"

        # ════════════════════════════════════════════════════════════════════════
        # Rule K – Volatility (변동성 급등 구간 소량 진입)
        # ════════════════════════════════════════════════════════════════════════
        elif variant.key == "K":
            high_vol = decision.features.short_volatility >= 0.012
            very_high_vol = decision.features.short_volatility >= 0.020
            vol_entry = (
                high_vol
                and market_state in {"bull", "box"}
                and decision.signal.level in {"medium", "strong", "very_strong"}
                and market_pressure >= 0.05
            )
            vol_transition = b2b_confirmed and high_vol and market_pressure >= 0.00
            entry_allowed = vol_entry or vol_transition
            if vol_entry:
                # 변동성 클수록 진입 크기 축소, 손절 강화
                vol_scale = 1.0 - min((decision.features.short_volatility - 0.012) / 0.020, 0.40)
                buy_multiplier *= 0.70 * vol_scale
                sell_multiplier *= 1.55
                take_profit_pct *= 0.88  # 빠른 TP
                stop_loss_pct *= 0.72  # 타이트 손절
                action_reason = "volatility_spike_entry"
            elif vol_transition:
                vol_scale = 1.0 - min((decision.features.short_volatility - 0.012) / 0.025, 0.35)
                buy_multiplier *= 0.62 * vol_scale
                sell_multiplier *= 1.45
                take_profit_pct *= 0.85
                stop_loss_pct *= 0.70
                action_reason = "volatility_transition_entry"
            else:
                buy_multiplier = 0.0
                sell_multiplier *= 1.80 if very_high_vol else 1.40
                action_reason = "volatility_hold"

        # ════════════════════════════════════════════════════════════════════════
        # Rule L – Hybrid (추세형 B + 방어형 C 자동 혼합)
        # ════════════════════════════════════════════════════════════════════════
        elif variant.key == "L":
            if market_state == "bull":
                # 상승장: 추세형에 가깝게
                pressure_weight = max(market_pressure, 0.0)
                buy_multiplier *= 1.20 + pressure_weight * 0.40
                sell_multiplier *= 0.60
                take_profit_pct *= 1.25 + pressure_weight * 0.20
                stop_loss_pct *= 1.10
                action_reason = "hybrid_bull_trend"
            elif market_state == "bear":
                if b2b_confirmed:
                    buy_multiplier *= 0.55
                    sell_multiplier *= 1.30
                    take_profit_pct *= 0.85
                    stop_loss_pct *= 0.75
                    entry_allowed = True
                    action_reason = "hybrid_bear_transition"
                else:
                    # 하락장: 방어형에 가깝게
                    entry_allowed = b2b >= 0.35
                    buy_multiplier *= 0.35 if b2b >= 0.35 else 0.0
                    sell_multiplier *= 1.85
                    take_profit_pct *= 0.72
                    stop_loss_pct *= 0.68
                    action_reason = "hybrid_bear_defense" if not entry_allowed else "hybrid_bear_watch"
            else:  # box
                # 박스권: 위치에 따라 추세/방어 비중 조절
                lower_zone = box_position is None or box_position <= 0.45
                mid_zone = box_position is not None and 0.45 < box_position <= 0.68
                if lower_zone:
                    buy_multiplier *= 0.85  # 방어형 쪽 비중
                    sell_multiplier *= 1.20
                    take_profit_pct *= 0.90
                    stop_loss_pct *= 0.85
                    action_reason = "hybrid_box_lower_balanced"
                elif mid_zone:
                    buy_multiplier *= 0.60
                    sell_multiplier *= 1.30
                    take_profit_pct *= 0.88
                    stop_loss_pct *= 0.88
                    action_reason = "hybrid_box_mid_balanced"
                else:
                    entry_allowed = False
                    buy_multiplier = 0.0
                    sell_multiplier *= 1.55
                    action_reason = "hybrid_box_upper_block"
                if b2b_confirmed and entry_allowed:
                    buy_multiplier *= 1.15
                    action_reason += "_transition_boost"

        # ════════════════════════════════════════════════════════════════════════
        # Rule M – Breakout Chaser (돌파추격형)
        # ════════════════════════════════════════════════════════════════════════
        elif variant.key == "M":
            strong_momentum = market_state == "bull" and market_pressure >= 0.15 and decision.signal.level in {"strong", "very_strong"}
            entry_allowed = strong_momentum
            if strong_momentum:
                pressure_boost = 1.0 + (market_pressure - 0.15) * 1.20
                buy_multiplier *= 1.25 * pressure_boost
                sell_multiplier *= 0.80
                take_profit_pct *= 1.15
                stop_loss_pct *= 1.05
                action_reason = "breakout_chase_surge"
            else:
                buy_multiplier = 0.0
                sell_multiplier *= 1.50
                action_reason = "breakout_chase_hold"

        # ════════════════════════════════════════════════════════════════════════
        # Rule N – Contrarian Volatility (역변동성형)
        # ════════════════════════════════════════════════════════════════════════
        elif variant.key == "N":
            high_vol = decision.features.short_volatility >= 0.010
            extreme_position = box_position is not None and (box_position <= 0.18 or box_position >= 0.82)
            entry_allowed = market_state == "box" and high_vol and extreme_position and decision.signal.level != "weak"
            if entry_allowed:
                is_bottom = box_position <= 0.18
                buy_multiplier *= 0.85 if is_bottom else 0.40
                sell_multiplier *= 1.35 if is_bottom else 1.65
                take_profit_pct *= 0.90
                stop_loss_pct *= 0.80
                action_reason = "contrarian_vol_bottom" if is_bottom else "contrarian_vol_top"
            else:
                buy_multiplier = 0.0
                sell_multiplier *= 1.50
                action_reason = "contrarian_vol_hold"

        # ════════════════════════════════════════════════════════════════════════
        # Rule O – Aggressive Trend (공격추세형)
        # 실제 market_pressure 분포(평균 0.019, 최대 ~0.05)에 맞춰
        # 임계값을 0.02로 현실화. 상승장에서 weak 신호도 보수적 스케일(0.60x)로 허용.
        # ════════════════════════════════════════════════════════════════════════
        elif variant.key == "O":
            strong_bull = market_state == "bull" and decision.signal.level in {"medium", "strong", "very_strong"}
            weak_bull = market_state == "bull" and decision.signal.level == "weak"
            # 실제 압력 분포(평균 0.019, 최대 0.05) 기준: 0.02면 약 36% 허용
            entry_allowed = (strong_bull or weak_bull) and market_pressure >= 0.02
            if strong_bull and market_pressure >= 0.02:
                # medium 이상 신호 + 압력 충분: 공격적 진입
                pressure_boost = 1.0 + max(market_pressure - 0.02, 0.0) * 1.50
                buy_multiplier *= 1.45 * pressure_boost
                sell_multiplier *= 0.40
                take_profit_pct *= 1.30
                stop_loss_pct *= 1.10
                action_reason = "aggressive_trend_bull"
            elif weak_bull and market_pressure >= 0.02:
                # weak 신호지만 압력이 양수: 축소 진입 (60% 스케일)
                buy_multiplier *= 0.60
                sell_multiplier *= 0.70
                take_profit_pct *= 0.90
                stop_loss_pct *= 0.95
                action_reason = "aggressive_trend_bull_weak"
            else:
                buy_multiplier = 0.0
                sell_multiplier *= 2.00
                action_reason = "aggressive_trend_hold"

        # ════════════════════════════════════════════════════════════════════════
        # Rule P – Long-term Trend (추세장기형)
        # 넓은 SL로 변동성을 견디며 상승 추세를 길게 보유해 복리 수익을 극대화합니다.
        # ════════════════════════════════════════════════════════════════════════
        elif variant.key == "P":
            bull_trend = market_state == "bull" and decision.signal.level in {"medium", "strong", "very_strong"}
            transition_entry = b2b_confirmed and decision.signal.level in {"medium", "strong", "very_strong"}
            entry_allowed = bull_trend or transition_entry
            if bull_trend:
                # 압력이 높을수록 더 공격적으로 진입, 넓은 TP/SL 유지
                pressure_boost = 1.0 + max(market_pressure - 0.05, 0.0) * 1.20
                buy_multiplier *= 1.60 * pressure_boost
                sell_multiplier *= 0.35
                take_profit_pct *= 1.35  # 기본 TP 5.5% 유지하여 큰 추세 포착
                stop_loss_pct *= 1.20   # 넓은 SL로 중간 되돌림 버팀
                action_reason = "long_trend_bull_entry"
            elif transition_entry:
                boost = 1.0 + (b2b - 0.60) * 1.00
                buy_multiplier *= 1.20 * boost
                sell_multiplier *= 0.50
                take_profit_pct *= 1.20
                stop_loss_pct *= 1.10
                action_reason = "long_trend_transition_entry"
            else:
                buy_multiplier = 0.0
                sell_multiplier *= 2.20 if market_state == "bear" else 1.60
                action_reason = "long_trend_hold"

        # ════════════════════════════════════════════════════════════════════════
        # Rule Q – Volatility-Adaptive (변동적응형)
        # 단기 변동성에 맞춰 TP/SL을 실시간 조율하여 불필요한 청산을 방지합니다.
        # ════════════════════════════════════════════════════════════════════════
        elif variant.key == "Q":
            short_vol = decision.features.short_volatility
            # 변동성이 낮을수록 더 적극적, 높을수록 방어적
            vol_adjustment = max(1.0 - (short_vol / 0.04), 0.50)  # 0.50 ~ 1.0 범위
            vol_inverse = min(1.0 + (short_vol / 0.04), 1.80)     # 1.0 ~ 1.8 범위

            bull_entry = market_state == "bull" and decision.signal.level in {"medium", "strong", "very_strong"}
            box_entry = (
                market_state == "box"
                and box_position is not None
                and box_position <= 0.50
                and decision.signal.level != "weak"
            )
            transition_entry = b2b_confirmed and market_pressure >= -0.05
            entry_allowed = bull_entry or box_entry or transition_entry

            if bull_entry:
                buy_multiplier *= 1.05 * vol_adjustment  # 변동성 높으면 진입 축소
                sell_multiplier *= 1.00
                take_profit_pct *= vol_inverse            # 변동성 높으면 TP 확대 (빠져나오기)
                stop_loss_pct *= vol_inverse              # 변동성 높으면 SL 확대 (휩소 방지)
                action_reason = "vol_adaptive_bull_entry"
            elif box_entry:
                buy_multiplier *= 0.90 * vol_adjustment
                sell_multiplier *= 1.15
                take_profit_pct *= vol_inverse
                stop_loss_pct *= vol_inverse
                action_reason = "vol_adaptive_box_entry"
            elif transition_entry:
                buy_multiplier *= 0.80 * vol_adjustment
                sell_multiplier *= 1.10
                take_profit_pct *= vol_inverse
                stop_loss_pct *= vol_inverse
                action_reason = "vol_adaptive_transition_entry"
            else:
                buy_multiplier = 0.0
                sell_multiplier *= 1.60 if market_state == "bear" else 1.20
                action_reason = "vol_adaptive_hold"

        # ════════════════════════════════════════════════════════════════════════
        # Rule R – Rebound Breakout (반등돌파형)
        # 하락세 진정 및 상승 반전 초입에 공격적으로 진입하여 큰 반등 수익을 포착합니다.
        # ════════════════════════════════════════════════════════════════════════
        elif variant.key == "R":
            # 하락→상승 전환 확인이 핵심 조건
            reversal_confirmed = b2b_confirmed and decision.signal.level in {"medium", "strong", "very_strong"}
            # 박스 하단 반등: 극단 하단(30% 이하)에서 반등 신호
            box_reversal = (
                market_state == "box"
                and box_position is not None
                and box_position <= 0.30
                and market_pressure >= 0.00
                and decision.signal.level in {"medium", "strong", "very_strong"}
            )
            # bear 시장에서 전환 임박 (b2b 점수 높을 때)
            bear_reversal = (
                market_state == "bear"
                and b2b >= 0.55
                and decision.signal.level in {"strong", "very_strong"}
            )
            entry_allowed = reversal_confirmed or box_reversal or bear_reversal

            if reversal_confirmed:
                # 전환 확인 시 가장 공격적으로 진입
                boost = 1.0 + (b2b - 0.60) * 1.50
                buy_multiplier *= 1.80 * boost
                sell_multiplier *= 0.45
                take_profit_pct *= 1.25  # 반등의 큰 폭을 길게 가져감
                stop_loss_pct *= 1.05
                action_reason = "reversal_breakout_confirmed"
            elif box_reversal:
                buy_multiplier *= 1.40
                sell_multiplier *= 0.65
                take_profit_pct *= 1.10
                stop_loss_pct *= 0.95
                action_reason = "reversal_box_bottom_entry"
            elif bear_reversal:
                buy_multiplier *= 1.20
                sell_multiplier *= 0.70
                take_profit_pct *= 1.15
                stop_loss_pct *= 1.00
                action_reason = "reversal_bear_bottom_entry"
            else:
                buy_multiplier = 0.0
                sell_multiplier *= 2.00 if market_state == "bear" else 1.50
                action_reason = "reversal_hold"

        # ── Additional fine-grained scalping candidates Y–AD ───────────────────
        elif variant.key == "Y":
            entry_allowed = (
                decision.signal.level in {"medium", "strong", "very_strong"}
                and market_pressure >= -0.05
                and (market_state == "bull" or (market_state == "box" and box_position is not None and box_position <= 0.45))
                and decision.features.short_volatility <= 0.012
            )
            buy_multiplier *= 1.0 if entry_allowed else 0.0
            action_reason = "low_cost_scalp_entry" if entry_allowed else "low_cost_scalp_wait"
        elif variant.key == "Z":
            pullback_reclaim = (
                market_state == "bull" and decision.features.ret_30s < 0
                and decision.features.ma_trend > 0
                and decision.signal.level in {"medium", "strong", "very_strong"}
            )
            entry_allowed = pullback_reclaim or b2b_confirmed
            buy_multiplier *= 1.15 if pullback_reclaim else (0.70 if entry_allowed else 0.0)
            sell_multiplier *= 0.80 if market_state == "bull" else 1.35
            action_reason = "trend_pullback_reclaim" if entry_allowed else "trend_pullback_wait"
        elif variant.key == "AA":
            entry_allowed = (
                decision.signal.level in {"strong", "very_strong"}
                and (market_state == "bull" or b2b_confirmed or (market_state == "box" and box_position is not None and box_position <= 0.30))
            )
            buy_multiplier *= 0.8 if entry_allowed else 0.0
            sell_multiplier *= 1.4
            action_reason = "low_drawdown_confirmed_entry" if entry_allowed else "low_drawdown_wait"
        elif variant.key == "AB":
            entry_allowed = market_state == "bull" and market_pressure >= 0.12 and decision.signal.level in {"strong", "very_strong"}
            buy_multiplier *= 1.25 if entry_allowed else 0.0
            sell_multiplier *= 0.75
            take_profit_pct *= 1.10
            action_reason = "momentum_confirmed_entry" if entry_allowed else "momentum_confirmation_wait"
        elif variant.key == "AC":
            volatility = max(decision.features.short_volatility, 0.0001)
            risk_scale = min(max(0.006 / volatility, 0.35), 1.0)
            entry_allowed = (
                decision.signal.level in {"medium", "strong", "very_strong"}
                and market_pressure >= 0.02
                and market_state != "bear"
            )
            buy_multiplier *= risk_scale if entry_allowed else 0.0
            sell_multiplier *= 1.0 + ((1.0 - risk_scale) * 0.8)
            take_profit_pct *= risk_scale
            stop_loss_pct *= risk_scale
            action_reason = "volatility_scaled_entry" if entry_allowed else "volatility_scaled_wait"
        elif variant.key == "AD":
            entry_allowed = (
                decision.signal.level in {"medium", "strong", "very_strong"}
                and (market_pressure >= 0.06 or b2b_confirmed)
                and market_state in {"bull", "box"}
            )
            buy_multiplier *= 1.0 if entry_allowed else 0.0
            if market_pressure < 0:
                sell_multiplier *= 1.25
            take_profit_pct *= 1.05
            action_reason = "balanced_reward_risk_entry" if entry_allowed else "balanced_reward_risk_wait"

        # ── Global: volatility penalty ─────────────────────────────────────────
        volatility_penalty = min(max(decision.features.short_volatility / 0.02, 0.0), 1.0)
        if volatility_penalty > 0.5:
            buy_multiplier *= 1.0 - ((volatility_penalty - 0.5) * 0.35)
            sell_multiplier *= 1.0 + ((volatility_penalty - 0.5) * 0.28)
            stop_loss_pct *= 0.88

        # ── Global: weak signal guard ──────────────────────────────────────────
        if decision.signal.level == "weak":
            if variant.key == "B":
                entry_allowed = entry_allowed and market_state == "bull" and market_pressure >= 0.12
                buy_multiplier *= 0.60
            elif variant.key == "C":
                buy_multiplier *= 0.55
            elif variant.key in {"D", "E", "F"}:
                if not b2b_confirmed:
                    entry_allowed = False
                    buy_multiplier = 0.0
            else:
                buy_multiplier *= 0.72

        # ── Apply transition buy boost (stacked on top of per-variant logic) ───
        if entry_allowed and transition_buy_boost > 1.0:
            buy_multiplier *= transition_buy_boost

        # ── Bull→bear forced sell: amplify sell multiplier ─────────────────────
        if forced_sell:
            if variant.key == "O":
                sell_multiplier *= 2.50
            else:
                sell_multiplier *= self.BULL_TO_BEAR_SELL_BOOST
            # Lower take-profit so any remaining profit is banked quickly
            take_profit_pct *= 0.55
            entry_allowed = False
            buy_multiplier = 0.0

        stop_loss_pct = round(
            min(
                max(stop_loss_pct, 0.0012),
                max(self.SCALPING_MAX_STOP_LOSS_PCT, variant.stop_loss_pct)
                if variant.key in self.DONCHIAN_KEYS else self.SCALPING_MAX_STOP_LOSS_PCT,
            ),
            6,
        )
        if entry_allowed and (1 + self._execution_drag) * (1 - stop_loss_pct) >= 1:
            # Skip an entry whose estimated fill puts the current quote at
            # or below the stop before the market has moved.
            entry_allowed = False
            buy_multiplier = 0.0
            action_reason = "donchian_entry_inside_stop_buffer" if variant.key in self.DONCHIAN_KEYS else "entry_inside_stop_buffer"
        return DemoRuleVariantPolicy(
            buy_multiplier=round(max(buy_multiplier, 0.0), 4),
            sell_multiplier=round(max(sell_multiplier, 0.0), 4),
            take_profit_pct=round(
                min(
                    max(take_profit_pct, (self._trading_fee_rate * 2) + self.SCALPING_MIN_NET_TARGET_PCT),
                    self.SCALPING_MAX_TAKE_PROFIT_PCT,
                ),
                6,
            ),
            stop_loss_pct=stop_loss_pct,
            entry_allowed=entry_allowed,
            action_reason=action_reason,
            market_state=market_state,
            market_pressure=round(market_pressure, 4),
            box_position=None if box_position is None else round(box_position, 4),
            bear_to_bull_score=round(b2b, 4),
            bull_to_bear_score=round(bu2be, 4),
            transition_buy_boost=round(transition_buy_boost, 4),
            forced_sell=forced_sell,
        )

    # ──────────────────────────────────────────────────────────────────────────
    # Shadow portfolio simulation
    # ──────────────────────────────────────────────────────────────────────────

    def _liquidation_price(self, price: float) -> float:
        return price * (1 - self._execution_drag) * (1 - self._trading_fee_rate)

    @staticmethod
    def _stop_triggered(shadow: ShadowPortfolio, policy: DemoRuleVariantPolicy, price: float) -> bool:
        stop = shadow.stop_price
        if stop is None:
            stop = shadow.avg_buy_price * (1 - policy.stop_loss_pct)
        return price <= stop

    def _maybe_shadow_buy(
        self,
        *,
        shadow: ShadowPortfolio,
        policy: DemoRuleVariantPolicy,
        decision: TradeDecisionResult,
        current_price: float,
    ) -> str:
        # ── 연속 손절 쿨다운: 쿨다운 남아있으면 신규 매수 차단 ────────────
        if shadow.cooling_off_ticks_remaining > 0:
            shadow.cooling_off_ticks_remaining = max(shadow.cooling_off_ticks_remaining - 1, 0)
            return "hold"
        if not policy.entry_allowed:
            return "hold"
        sized_amount = decision.sizing.buy_amount
        buy_amount = min(
            max(sized_amount * policy.buy_multiplier, 0.0),
            sized_amount,
            shadow.cash_balance / (1 + self._trading_fee_rate),
        )
        if buy_amount <= 0 or buy_amount < self._order_rules.min_order_amount_krw:
            return "hold"
        fill_price = current_price * (1 + self._execution_drag)
        quantity = floor(buy_amount / fill_price * 100_000_000) / 100_000_000
        if quantity <= 0:
            return "hold"
        if shadow.asset_balance <= 0:
            shadow.cycle_start_cash = shadow.cash_balance
            shadow.cycle_realized_pnl = 0.0
            shadow.cycle_had_stop_loss = False
            # Match the order stop's fill-price basis. Fees belong in P&L.
            shadow.stop_price = fill_price * (1 - policy.stop_loss_pct)
        notional = quantity * fill_price
        fee = round(notional * self._trading_fee_rate, 2)
        total_cost = (shadow.avg_buy_price * shadow.asset_balance) + notional + fee
        shadow.asset_balance = round(shadow.asset_balance + quantity, 8)
        shadow.cash_balance = round(shadow.cash_balance - notional - fee, 2)
        shadow.avg_buy_price = 0.0 if shadow.asset_balance <= 0 else total_cost / shadow.asset_balance
        shadow.holding_ticks = 0
        return "buy"

    def _maybe_shadow_sell(
        self,
        *,
        shadow: ShadowPortfolio,
        policy: DemoRuleVariantPolicy,
        decision: TradeDecisionResult,
        current_price: float,
    ) -> str:
        if shadow.avg_buy_price <= 0:
            return "hold"
        profit_pct = (current_price - shadow.avg_buy_price) / shadow.avg_buy_price
        stop_loss_triggered = self._stop_triggered(shadow, policy, current_price)
        is_donchian = policy.action_reason.startswith("donchian_")
        # High box position exit: use resolved box_position
        net_return = self._liquidation_price(current_price) / shadow.avg_buy_price - 1
        box_high_exit = (
            policy.market_state == "box"
            and self._resolved_box_high_exit(policy=policy)
            and net_return >= max(BOX_MIN_NET_PROFIT_PCT, 2 * self._trading_fee_rate)
        )
        # ── 하락장 즘시 전량 매도: bear 진입 시 최소 80% 이상 신속 철수 ─────
        is_bear_market = decision.regime.market_state == "bear" and not is_donchian
        time_exit = (
            not is_donchian
            and shadow.holding_ticks >= self.SCALPING_MAX_HOLD_TICKS
            and self._liquidation_price(current_price) >= shadow.avg_buy_price * (1 + 0.0003)
        )
        should_exit = (
            (profit_pct >= policy.take_profit_pct and net_return >= self.SCALPING_MIN_NET_TARGET_PCT and not is_donchian)
            or stop_loss_triggered
            or is_bear_market
            or (box_high_exit and not is_donchian)
            or policy.forced_sell  # bull→bear transition forced exit
            or time_exit
        )
        if not should_exit:
            return "hold"
        base_sell_ratio = decision.sizing.sell_ratio if decision.sizing.sell_ratio > 0 else 0.35
        # Forced sell / bear market: use a higher sell ratio (80% minimum) to clear position
        if policy.forced_sell or is_bear_market:
            base_sell_ratio = max(base_sell_ratio, 0.80)
        sell_ratio = 1.0 if is_donchian or stop_loss_triggered else min(max(base_sell_ratio * policy.sell_multiplier, 0.1), 1.0)
        fill_price = current_price * (1 - self._execution_drag)
        resolved_exit = self._order_rules.resolve_exit_quantity(
            quantity=shadow.asset_balance, current_price=fill_price, requested_exit_ratio=sell_ratio,
        )
        quantity = resolved_exit["quantity"]
        if quantity <= 0:
            return "hold"
        proceeds = quantity * fill_price
        fee = round(proceeds * self._trading_fee_rate, 2)
        cost_basis = shadow.avg_buy_price * quantity
        pnl = proceeds - fee - cost_basis
        shadow.cash_balance = round(shadow.cash_balance + proceeds - fee, 2)
        shadow.asset_balance = round(max(shadow.asset_balance - quantity, 0.0), 8)
        shadow.cycle_realized_pnl = round(shadow.cycle_realized_pnl + pnl, 2)
        if stop_loss_triggered:
            shadow.cycle_had_stop_loss = True
        if shadow.asset_balance <= 0:
            shadow.asset_balance = 0.0
            shadow.avg_buy_price = 0.0
            shadow.stop_price = None
            shadow.holding_ticks = 0
            cycle_pnl = shadow.cycle_realized_pnl
            cycle_start_cash = max(float(shadow.cycle_start_cash or 0.0), 1.0)
            cycle_return = cycle_pnl / cycle_start_cash
            shadow.cycle_returns = list(shadow.cycle_returns or [])
            shadow.cycle_returns.append(round(cycle_return, 6))
            if len(shadow.cycle_returns) > 100:
                del shadow.cycle_returns[:-100]
            shadow.completed_cycle_count += 1
            shadow.trade_count += 1
            if cycle_pnl > 0:
                shadow.win_count += 1
                shadow.gross_profit = round(shadow.gross_profit + cycle_pnl, 2)
                shadow.consecutive_stop_loss_count = 0
            else:
                shadow.loss_count += 1
                shadow.gross_loss = round(shadow.gross_loss + abs(cycle_pnl), 2)
            if shadow.cycle_had_stop_loss:
                shadow.stop_loss_count += 1
            # Reset each candidate to the same starting bankroll after a round trip.
            self._update_drawdown(shadow=shadow, equity=shadow.cash_balance)
            shadow.cash_balance = round(cycle_start_cash, 2)
            shadow.peak_equity = cycle_start_cash
            shadow.cycle_start_cash = None
            shadow.cycle_realized_pnl = 0.0
            shadow.cycle_had_stop_loss = False
        shadow.realized_pnl = round(shadow.realized_pnl + pnl, 2)
        if stop_loss_triggered:
            # ── 연속 손절 카운터 업데이트 ─────────────────────────────────
            shadow.consecutive_stop_loss_count += 1
            if shadow.consecutive_stop_loss_count >= self.CONSECUTIVE_STOP_LOSS_COOLDOWN_TRIGGER:
                shadow.cooling_off_ticks_remaining = self.CONSECUTIVE_STOP_LOSS_COOLDOWN_TICKS
        return "sell"

    # ──────────────────────────────────────────────────────────────────────────
    # Box position resolution (prefers dynamic range)
    # ──────────────────────────────────────────────────────────────────────────

    def _resolve_box_position(
        self,
        *,
        decision: TradeDecisionResult,
        current_price: float,
        transition: TransitionState,
    ) -> float | None:
        """Return the best available box-position estimate.

        Priority:
        1. Dynamic box position from transition state (history-based) – most stable.
        2. Static box position from regime snapshot (single-tick based) – fallback.
        """
        if transition.dynamic_box_position is not None:
            return transition.dynamic_box_position
        return self._static_box_position(decision=decision, current_price=current_price)

    @staticmethod
    def _resolved_box_high_exit(*, policy: DemoRuleVariantPolicy) -> bool:
        """Trigger exit when price is near the top of the resolved box."""
        return policy.box_position is not None and policy.box_position >= 0.80

    @staticmethod
    def _static_box_position(*, decision: TradeDecisionResult, current_price: float) -> float | None:
        low = decision.regime.box_range_low
        high = decision.regime.box_range_high
        if low is None or high is None or high <= low:
            return None
        return max(min((current_price - low) / (high - low), 1.0), 0.0)

    # ──────────────────────────────────────────────────────────────────────────
    # Score helpers
    # ──────────────────────────────────────────────────────────────────────────

    @staticmethod
    def _update_drawdown(*, shadow: ShadowPortfolio, equity: float) -> None:
        if shadow.peak_equity is None or equity > shadow.peak_equity:
            shadow.peak_equity = equity
            return
        if shadow.peak_equity <= 0:
            return
        drawdown = (shadow.peak_equity - equity) / shadow.peak_equity
        shadow.max_drawdown_pct = max(shadow.max_drawdown_pct, drawdown)

    @staticmethod
    def _market_pressure(decision: TradeDecisionResult) -> float:
        momentum = max(min(decision.features.ret_30s / 0.02, 1.0), -1.0)
        imbalance = max(min(decision.features.orderbook_imbalance / 0.35, 1.0), -1.0)
        ma_trend = max(min(decision.features.ma_trend / 0.01, 1.0), -1.0)
        return max(min((momentum * 0.5) + (imbalance * 0.35) + (ma_trend * 0.15), 1.0), -1.0)

    @staticmethod
    def _leader_score(item: dict[str, object]) -> tuple[float, float, int]:
        profit_rate = float(item.get("comparison_profit_rate") or 0.0)
        trade_count = int(item.get("comparison_cycle_count") or 0)
        max_drawdown_pct = float(item.get("max_drawdown_pct") or 0.0)
        return profit_rate, -max_drawdown_pct, trade_count

    @staticmethod
    def _candidate_score(item: dict[str, object]) -> tuple[float, float, int]:
        return (
            float(item.get("comparison_profit_rate") or 0.0),
            -float(item.get("max_drawdown_pct") or 0.0),
            int(item.get("completed_cycle_count") or 0),
        )

    @classmethod
    def _promotion_eligible(cls, item: dict[str, object]) -> bool:
        """Apply the same evidence requirements to new and incumbent leaders."""
        profit_factor = item.get("profit_factor")
        stop_loss_rate = item.get("stop_loss_rate")
        eligible = (
            float(item.get("comparison_profit_rate", item.get("profit_rate")) or 0.0) > 0.0
            and float(item.get("realized_pnl") or 0.0) > 0.0
            and int(item.get("trade_count") or 0) >= cls.MIN_PROMOTION_TRADES
            and profit_factor is not None
            and float(profit_factor) > 1.0
            and stop_loss_rate is not None
            and float(stop_loss_rate) <= cls.MAX_PROMOTION_STOP_LOSS_RATE
        )
        item["promotion_eligible"] = eligible
        return eligible

    @staticmethod
    def _leader_reason(leader: dict[str, object]) -> str:
        b2b = float(leader.get("bear_to_bull_score") or 0.0)
        bu2be = float(leader.get("bull_to_bear_score") or 0.0)
        transition_note = ""
        if b2b >= 0.60:
            transition_note = f" (하락→상승 전환 점수: {b2b:.2f})"
        elif bu2be >= 0.60:
            transition_note = f" (상승→하락 전환 점수: {bu2be:.2f})"
        return (
            f"승격 기준을 충족한 후보 중 {leader['variant_label']}의 "
            f"최근 {leader['comparison_cycle_count']}회 평균 수익률이 "
            f"{float(leader['comparison_profit_rate']):.4%}로 가장 높습니다.{transition_note}"
        )

    @classmethod
    def _no_positive_leader_reason(
        cls,
        candidate: dict[str, object],
        previous_applied: dict[str, object] | None,
    ) -> str:
        applied_text = (
            "" if previous_applied is None
            else f" 기존 {previous_applied['variant_label']}의 적용을 해제했습니다."
        )
        return (
            f"승격 기준을 충족한 룰이 없어 매수를 대기합니다.{applied_text} "
            f"완료 거래 {cls.MIN_PROMOTION_TRADES}회 이상, 최근 {cls.MIN_RULE_SELECTION_CYCLES}회 평균 수익률과 "
            f"누적 실현손익 양수, 손익비(총이익/총손실) 1 초과, "
            f"손절률 {cls.MAX_PROMOTION_STOP_LOSS_RATE:.0%} 이하가 필요합니다. "
            f"현재 비교 후보는 {candidate['variant_label']}입니다."
        )

    @staticmethod
    def _empty_report() -> dict[str, object]:
        return {
            "leader_key": None,
            "leader_label": None,
            "leader_reason": "현재가가 없어 다중 룰 동시 테스트를 실행하지 못했습니다.",
            "candidate_leader_key": None,
            "candidate_leader_label": None,
            "candidate_leader_profit_rate": None,
            "promotion_eligible": False,
            "selection_changed": False,
            "selection_type": None,
            "previous_variant_key": None,
            "previous_variant_label": None,
            "previous_variant_profit_rate": None,
            "applied_variant_key": None,
            "applied_variant_label": None,
            "applied_variant_profit_rate": None,
            "market_state": None,
            "market_state_label": None,
            "bear_to_bull_score": 0.0,
            "bull_to_bear_score": 0.0,
            "bear_to_bull_confirmed": False,
            "bull_to_bear_confirmed": False,
            "dynamic_box_low": None,
            "dynamic_box_high": None,
            "dynamic_box_position": None,
            "results": [],
        }
