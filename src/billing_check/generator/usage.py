"""S3-b 원천 사용량 생성 (설계서 STEP 2 ⑥, 5.2).

계약이 유효한 달마다 API_CALL·STORAGE 사용량을 1행씩 만든다 → 청구서 1,250건 × 2 = 2,500행.
원천 사용량은 '계량 시스템이 집계한 정확한 값'이다. 오류는 청구 단계(S3-d)에서 넣는다.

생성 규칙
1. 계약별 기준량: 요금제별 범위에서 무작위. 무료 제공량보다 적은 계약도 일부 생긴다(사용료 0원 사례).
2. 월 사용량 = 기준량 × (1 + 월 성장률)^t × 변동(±15%), 단 전월 대비 변화는 ±20% 이내로 자른다.
3. STORAGE는 월 최대 사용량을 GB 단위로 올림한 정수.
4. R07 오탐 방지: 정상 청구액이 '전월의 150% 이상 + 50,000원 이상 증가'가 되면 그 계약만 다시 뽑는다.
   이것은 시나리오 정답을 분명하게 만드는 생성 조건이며, 탐지 엔진이 정답을 보는 것과는 다르다(설계서 5.2).
5. 경계 사례: 사용량 0인 달(API, 약 1%, 계약당 3개월까지), 사용량 = 무료 제공량과 정확히 같은 달(3건).
   금액이 바뀌지 않는 달에서만 골라, 경계 사례 때문에 R07 기준을 넘는 일이 없게 한다.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import pairwise

import numpy as np
import pandas as pd

from billing_check.billing.calculator import reprice_from_source
from billing_check.billing.rates import BillingPeriod, Rate, find_effective_rate
from billing_check.codes import SPIKE_MIN_INCREASE_KRW, SPIKE_RATIO_PCT, USAGE_ITEMS, ChargeItem, PlanId
from billing_check.config import GenerationConfig
from billing_check.generator.master import MasterData, contracts_active_in
from billing_check.generator.seeds import stage_rng

USAGE_COLUMNS = [
    "usage_id", "contract_id", "usage_type", "usage_period_start", "usage_period_end", "quantity", "collected_at",
]

BASE_RANGES: dict[PlanId, dict[ChargeItem, tuple[int, int]]] = {
    # 요금제별 계약 기준량 범위 (참고: 무료 제공량 BASIC 1만 건·10GB / STANDARD 5만 건·50GB / PREMIUM 20만 건·200GB)
    PlanId.BASIC: {ChargeItem.API_CALL: (3_000, 40_000), ChargeItem.STORAGE: (5, 30)},
    PlanId.STANDARD: {ChargeItem.API_CALL: (60_000, 250_000), ChargeItem.STORAGE: (30, 120)},
    PlanId.PREMIUM: {ChargeItem.API_CALL: (150_000, 600_000), ChargeItem.STORAGE: (150, 400)},
}
MONTHLY_GROWTH = (0.0, 0.03)  # 계약별 월 성장률 범위
MONTHLY_NOISE = 0.15  # 월 변동 ±15%
MAX_MONTHLY_CHANGE = 0.20  # 전월 대비 최대 ±20%
MAX_ZERO_MONTHS_PER_CONTRACT = 3  # 한 계약이 1년 내내 0이 되지 않게
ZERO_USAGE_SHARE = 0.01  # 사용량 0인 달 비율 (청구서 기준)
EXACT_INCLUDED_ROWS = 3  # 사용량 = 무료 제공량인 행 수
MAX_RESAMPLE = 50  # 한 계약을 다시 뽑는 최대 횟수


class UsageGenerationError(RuntimeError):
    """규칙을 만족하는 사용량을 만들지 못했을 때 (설정이나 범위를 고쳐야 함)."""


@dataclass
class UsageResult:
    usage: pd.DataFrame
    zero_usage_ids: list[str] = field(default_factory=list)  # 사용량 0으로 만든 행
    exact_included_ids: list[str] = field(default_factory=list)  # 사용량 = 무료 제공량으로 만든 행
    resampled_contracts: dict[str, int] = field(default_factory=dict)  # R07 기준 때문에 다시 뽑은 계약과 횟수


def is_spike(previous_total: int, current_total: int) -> bool:
    """R07 기준(설계서 4.8): 당월이 전월의 150% 이상이고 증가액이 50,000원 이상."""
    return (
        current_total * 100 >= previous_total * SPIKE_RATIO_PCT
        and current_total - previous_total >= SPIKE_MIN_INCREASE_KRW
    )


def generate_usage(config: GenerationConfig, master: MasterData) -> UsageResult:
    rng = stage_rng(config.master_seed, "usage")
    rates = [Rate.from_record(r) for r in master.plan_rates.to_dict("records")]
    active_months = _active_months_by_contract(master, config.usage_months)

    series: dict[str, dict[ChargeItem, list[int]]] = {}
    resampled: dict[str, int] = {}
    for c in master.contracts.itertuples(index=False):
        months = active_months[c.contract_id]
        for attempt in range(MAX_RESAMPLE + 1):
            drawn = _draw_series(rng, PlanId(c.plan_id), len(months))
            if not _has_spike(c.plan_id, c.discount_pct, months, drawn, rates):
                break
        else:
            raise UsageGenerationError(f"{c.contract_id}: {MAX_RESAMPLE}번 다시 뽑아도 R07 기준을 넘습니다")
        if attempt:
            resampled[c.contract_id] = attempt
        series[c.contract_id] = drawn

    usage = _to_frame(master, active_months, series, rng)
    zero_ids = _make_zero_usage_months(usage, master, rates, rng, n=_count(len(usage) // 2, ZERO_USAGE_SHARE))
    exact_ids = _make_exact_included(usage, master, rates, rng, n=EXACT_INCLUDED_ROWS, exclude=set(zero_ids))
    return UsageResult(usage=usage, zero_usage_ids=zero_ids, exact_included_ids=exact_ids, resampled_contracts=resampled)


# ---------------------------------------------------------------------------
# 내부 함수
# ---------------------------------------------------------------------------


def _count(n_invoices: int, share: float) -> int:
    return int(n_invoices * share + 0.5)


def _active_months_by_contract(master: MasterData, usage_months: tuple[str, ...]) -> dict[str, list[str]]:
    months: dict[str, list[str]] = {cid: [] for cid in master.contracts["contract_id"]}
    for m in usage_months:
        for cid in contracts_active_in(master.contracts, m)["contract_id"]:
            months[cid].append(m)
    return months


def _draw_series(rng: np.random.Generator, plan: PlanId, n_months: int) -> dict[ChargeItem, list[int]]:
    """계약 하나의 월별 사용량. 전월 대비 변화는 ±20% 안으로 자른다."""
    out: dict[ChargeItem, list[int]] = {}
    for item in USAGE_ITEMS:
        lo, hi = BASE_RANGES[plan][item]
        base = rng.uniform(lo, hi)
        growth = rng.uniform(*MONTHLY_GROWTH)
        values, prev = [], None
        for t in range(n_months):
            x = base * (1 + growth) ** t * rng.uniform(1 - MONTHLY_NOISE, 1 + MONTHLY_NOISE)
            if prev is not None:
                x = min(max(x, prev * (1 - MAX_MONTHLY_CHANGE)), prev * (1 + MAX_MONTHLY_CHANGE))
            prev = x
            values.append(math.ceil(x) if item == ChargeItem.STORAGE else int(np.rint(x)))
        out[item] = values
    return out


def _monthly_totals(plan_id: str, discount_pct: int, months: list[str], qty: dict, rates: list[Rate]) -> list[int]:
    return [
        reprice_from_source(
            PlanId(plan_id), int(discount_pct), {item: qty[item][i] for item in USAGE_ITEMS}, rates, BillingPeriod.of_month(m)
        ).amount.total_amount
        for i, m in enumerate(months)
    ]


def _has_spike(plan_id: str, discount_pct: int, months: list[str], qty: dict, rates: list[Rate]) -> bool:
    totals = _monthly_totals(plan_id, discount_pct, months, qty, rates)
    return any(is_spike(prev, cur) for prev, cur in pairwise(totals))


def _to_frame(master: MasterData, active_months: dict[str, list[str]], series: dict, rng: np.random.Generator) -> pd.DataFrame:
    rows = []
    for cid, months in active_months.items():
        for i, m in enumerate(months):
            period = BillingPeriod.of_month(m)
            for item in USAGE_ITEMS:
                rows.append(
                    {
                        "contract_id": cid,
                        "usage_type": item,
                        "usage_period_start": period.start,
                        "usage_period_end": period.end,
                        "quantity": series[cid][item][i],
                        "collected_at": datetime.combine(period.end + timedelta(days=1), datetime.min.time())
                        + timedelta(hours=2, minutes=int(rng.integers(0, 60))),
                    }
                )
    item_order = {item: i for i, item in enumerate(USAGE_ITEMS)}
    df = pd.DataFrame(rows)
    df = df.sort_values(
        ["usage_period_start", "contract_id", "usage_type"], key=lambda s: s.map(item_order) if s.name == "usage_type" else s
    ).reset_index(drop=True)
    df.insert(0, "usage_id", [f"U{i:06d}" for i in range(1, len(df) + 1)])
    return df[USAGE_COLUMNS]


def _included_qty(master: MasterData, rates: list[Rate], contract_id: str, item: ChargeItem, period_start) -> int:
    plan = master.contracts.loc[master.contracts["contract_id"] == contract_id, "plan_id"].iloc[0]
    return find_effective_rate(rates, PlanId(plan), item, BillingPeriod.of_month(f"{period_start:%Y-%m}")).included_qty


def _make_zero_usage_months(
    usage: pd.DataFrame, master: MasterData, rates: list[Rate], rng: np.random.Generator, n: int
) -> list[str]:
    """API 사용량이 무료 제공량 이하인 달에서만 고른다 (계약당 최대 3개월).
    그 달 사용료가 원래 0원이라 0으로 바꿔도 청구액이 그대로다 → R07 기준을 넘을 수 없다."""
    api = usage[usage["usage_type"] == ChargeItem.API_CALL]
    included = api.apply(lambda r: _included_qty(master, rates, r.contract_id, ChargeItem.API_CALL, r.usage_period_start), axis=1)
    candidates = api[api["quantity"] <= included]
    per_contract: dict[str, int] = {}
    picked: list[str] = []
    for i in rng.permutation(len(candidates)):
        row = candidates.iloc[int(i)]
        if len(picked) == n:
            break
        if per_contract.get(row["contract_id"], 0) < MAX_ZERO_MONTHS_PER_CONTRACT:
            per_contract[row["contract_id"]] = per_contract.get(row["contract_id"], 0) + 1
            picked.append(row["usage_id"])
    if len(picked) < n:
        raise UsageGenerationError(f"사용량 0인 달을 {len(picked)}개만 골랐습니다 (필요 {n}개)")
    picked.sort()
    usage.loc[usage["usage_id"].isin(picked), "quantity"] = 0
    return [str(x) for x in picked]


def _make_exact_included(
    usage: pd.DataFrame, master: MasterData, rates: list[Rate], rng: np.random.Generator, n: int, exclude: set[str]
) -> list[str]:
    """사용량이 무료 제공량 이하인 행 중에서 골라 '무료 제공량과 정확히 같게' 만든다(사용료는 여전히 0원)."""
    pool = usage[~usage["usage_id"].isin(exclude)]
    included = pool.apply(lambda r: _included_qty(master, rates, r.contract_id, ChargeItem(r.usage_type), r.usage_period_start), axis=1)
    candidates = pool[(pool["quantity"] < included) & (pool["quantity"] > 0)]
    if len(candidates) < n:
        raise UsageGenerationError(f"무료 제공량 경계 사례 후보가 {len(candidates)}개뿐입니다 (필요 {n}개)")
    picked = sorted(rng.choice(candidates["usage_id"].to_numpy(), size=n, replace=False))
    for uid in picked:
        usage.loc[usage["usage_id"] == uid, "quantity"] = int(included[pool["usage_id"] == uid].iloc[0])
    return [str(x) for x in picked]
