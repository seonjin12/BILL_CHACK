"""S3-a 기준 정보 생성: 요금제·요율·담당자(고정값), 고객 100명, 계약 115건.

설계서 5.1.1의 고객 그룹 규칙
  G1 단일 계약 유지 67명 · G2 계약 2개 15명 · G3 기간 중 해지 8명 · G4 기간 중 신규 10명
고객 ID는 G1 → G2 → G3 → G4 순서로, 계약 ID는 고객 순서대로(G2의 두 번째 계약은 첫 계약 바로 다음) 발급한다.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

import numpy as np
import pandas as pd

from billing_check.billing.rates import BillingPeriod
from billing_check.codes import (
    ALLOWED_DISCOUNT_PCTS,
    SYSTEM_STAFF_ID,
    ContractStatus,
    CustomerStatus,
    CustomerType,
    PlanId,
    StaffRole,
)
from billing_check.config import GenerationConfig
from billing_check.generator.seeds import stage_rng

# ---------------------------------------------------------------------------
# 고정 기준 정보 (설계서 STEP 2 ②·③·⑤)
# ---------------------------------------------------------------------------

PLANS = [
    {"plan_id": PlanId.BASIC, "plan_name": "베이직", "plan_description": "소규모 트래픽용"},
    {"plan_id": PlanId.STANDARD, "plan_name": "스탠다드", "plan_description": "중규모 트래픽용"},
    {"plan_id": PlanId.PREMIUM, "plan_name": "프리미엄", "plan_description": "대규모 트래픽용"},
]

RATE_CARD = [
    # rate_id, plan_id, charge_item, unit, unit_price, included_qty, effective_from, effective_to
    ("R001", "BASIC", "BASE_FEE", "MONTH", 30_000, 0, date(2024, 1, 1), None),
    ("R002", "BASIC", "API_CALL", "CALL", 5, 10_000, date(2024, 1, 1), None),
    ("R003", "BASIC", "STORAGE", "GB", 500, 10, date(2024, 1, 1), None),
    ("R004", "STANDARD", "BASE_FEE", "MONTH", 100_000, 0, date(2024, 1, 1), None),
    ("R005", "STANDARD", "API_CALL", "CALL", 4, 50_000, date(2024, 1, 1), date(2026, 7, 31)),
    ("R006", "STANDARD", "API_CALL", "CALL", 3, 50_000, date(2026, 8, 1), None),  # 8월 단가 인하
    ("R007", "STANDARD", "STORAGE", "GB", 400, 50, date(2024, 1, 1), None),
    ("R008", "PREMIUM", "BASE_FEE", "MONTH", 300_000, 0, date(2024, 1, 1), None),
    ("R009", "PREMIUM", "API_CALL", "CALL", 3, 200_000, date(2024, 1, 1), None),
    ("R010", "PREMIUM", "STORAGE", "GB", 300, 200, date(2024, 1, 1), None),
]
RATE_COLUMNS = [
    "rate_id", "plan_id", "charge_item", "unit", "unit_price", "included_qty", "effective_from", "effective_to",
]

STAFF = [
    {"staff_id": SYSTEM_STAFF_ID, "staff_name": "시스템", "role": StaffRole.SYSTEM},
    {"staff_id": "S01", "staff_name": "김민준", "role": StaffRole.OPERATOR},
    {"staff_id": "S02", "staff_name": "이서연", "role": StaffRole.OPERATOR},
    {"staff_id": "S03", "staff_name": "박지훈", "role": StaffRole.OPERATOR},
    {"staff_id": "S04", "staff_name": "최유진", "role": StaffRole.APPROVER},
]

CUSTOMER_COLUMNS = ["customer_id", "customer_name", "customer_type", "signup_date", "customer_status"]
CONTRACT_COLUMNS = [
    "contract_id", "customer_id", "plan_id", "contract_start_date", "contract_end_date",
    "contract_status", "discount_pct", "contract_note",
]

# ---------------------------------------------------------------------------
# 생성 규칙 값
# ---------------------------------------------------------------------------

EXISTING_SIGNUP_FROM = date(2024, 1, 1)
EXISTING_SIGNUP_TO = date(2025, 9, 30)  # 기존 고객의 첫 계약은 늦어도 2025-10-01 시작
LAST_PRE_PERIOD_START = date(2025, 10, 1)  # '기간 전부터 유지' 계약의 가장 늦은 시작일

# 가상 회사명 재료. 실존 기업을 흉내 내지 않도록 흔한 순우리말 + 업종어 조합만 쓴다.
NAME_PREFIXES = [
    "한별", "푸른", "새솔", "다온", "가람", "누리", "모아", "바른", "하늘", "온새", "도담", "별빛",
    "시나브", "라온", "미리내", "아라", "해솔", "나래", "단비", "마루", "보람", "소담", "여울", "이음",
    "초롱", "한결", "해든", "온결", "다솜", "가온",
]
NAME_DOMAINS = [
    "데이터", "소프트", "커머스", "물류", "헬스", "에듀", "핀테크", "모빌리티", "미디어", "랩스",
    "클라우드", "네트웍스", "솔루션", "테크", "푸드",
]
LEGAL_FORMS = ["(주)", "주식회사 ", ""]  # 뒤에 붙이기 / 앞에 붙이기 / 없음

# 요금제 배정: 점수가 높을수록 상위 요금제. 대기업일수록 높게, 무작위 잡음을 더한다.
PLAN_AFFINITY = {CustomerType.ENTERPRISE: 2.0, CustomerType.SMB: 1.0, CustomerType.STARTUP: 0.0}
PLAN_AFFINITY_NOISE = 0.8

# 계약 할인율 분포 (0, 5, 10, 15%). 전체로 보면 약 60%가 할인 없음.
DISCOUNT_WEIGHTS = {
    CustomerType.ENTERPRISE: (0.20, 0.20, 0.30, 0.30),
    CustomerType.SMB: (0.60, 0.20, 0.15, 0.05),
    CustomerType.STARTUP: (0.80, 0.15, 0.05, 0.00),
}


@dataclass
class MasterData:
    plans: pd.DataFrame
    plan_rates: pd.DataFrame
    staff: pd.DataFrame
    customers: pd.DataFrame
    contracts: pd.DataFrame
    customer_groups: dict[str, str]  # customer_id → "G1"~"G4". 생성기 내부용, 파일로 내보내지 않는다


# ---------------------------------------------------------------------------
# 날짜 도우미
# ---------------------------------------------------------------------------


def first_of_next_month(d: date) -> date:
    return date(d.year + (d.month == 12), d.month % 12 + 1, 1)


def month_start(usage_month: str) -> date:
    return BillingPeriod.of_month(usage_month).start


def month_end(usage_month: str) -> date:
    return BillingPeriod.of_month(usage_month).end


def random_day(rng: np.random.Generator, start: date, end: date) -> date:
    """start ~ end(포함) 사이의 날짜 하나."""
    return start + timedelta(days=int(rng.integers(0, (end - start).days + 1)))


def expand_by_month(by_month: dict[str, int]) -> list[str]:
    """{"2026-06": 2, "2026-07": 1} → ["2026-06", "2026-06", "2026-07"] (월 순서)"""
    return [m for m in sorted(by_month) for _ in range(by_month[m])]


def contracts_active_in(contracts: pd.DataFrame, usage_month: str) -> pd.DataFrame:
    """그 달 전체에 유효한 계약 (설계서 3.6: 시작 ≤ 월초, 종료가 없거나 월말 ≤ 종료)."""
    p = BillingPeriod.of_month(usage_month)
    start_ok = contracts["contract_start_date"] <= p.start
    end_ok = contracts["contract_end_date"].map(lambda d: d is None or pd.isna(d) or p.end <= d)
    return contracts[start_ok & end_ok]


# ---------------------------------------------------------------------------
# 생성
# ---------------------------------------------------------------------------


def build_master_data(config: GenerationConfig) -> MasterData:
    customers, groups = _build_customers(config)
    contracts = _build_contracts(config, customers, groups)
    customers = _set_customer_status(customers, contracts)
    return MasterData(
        plans=pd.DataFrame(PLANS),
        plan_rates=pd.DataFrame(RATE_CARD, columns=RATE_COLUMNS),
        staff=pd.DataFrame(STAFF),
        customers=customers,
        contracts=contracts,
        customer_groups=groups,
    )


def _group_sequence(config: GenerationConfig) -> list[str]:
    g = config.groups
    return ["G1"] * g.g1_single + ["G2"] * g.g2_two_contracts + ["G3"] * g.g3_churned + ["G4"] * g.g4_new


def _assign_customer_types(config: GenerationConfig, groups: list[str], rng: np.random.Generator) -> list[CustomerType]:
    """유형별 인원을 정확히 맞추되, G2(계약 2개)는 대기업·중소기업에서만 고른다."""
    counts = config.customer_types
    big = [CustomerType.ENTERPRISE] * counts[CustomerType.ENTERPRISE] + [CustomerType.SMB] * counts[CustomerType.SMB]
    big = list(rng.permutation(big))
    n_g2 = groups.count("G2")
    g2_types, rest = big[:n_g2], big[n_g2:] + [CustomerType.STARTUP] * counts[CustomerType.STARTUP]
    rest = list(rng.permutation(rest))
    it_g2, it_rest = iter(g2_types), iter(rest)
    return [CustomerType(next(it_g2) if grp == "G2" else next(it_rest)) for grp in groups]


def _make_names(n: int, rng: np.random.Generator) -> list[str]:
    combos = [p + d for p in NAME_PREFIXES for d in NAME_DOMAINS]
    picked = rng.choice(len(combos), size=n, replace=False)
    names = []
    for idx in picked:
        form = LEGAL_FORMS[int(rng.integers(0, len(LEGAL_FORMS)))]
        base = combos[int(idx)]
        names.append(f"{form}{base}" if form == "주식회사 " else f"{base}{form}")
    return names


def _build_customers(config: GenerationConfig) -> tuple[pd.DataFrame, dict[str, str]]:
    rng = stage_rng(config.master_seed, "customers")
    groups = _group_sequence(config)
    types = _assign_customer_types(config, groups, rng)
    names = _make_names(len(groups), rng)
    g4_starts = iter(expand_by_month(config.groups.g4_start))

    rows, group_of = [], {}
    for i, (grp, ctype, name) in enumerate(zip(groups, types, names, strict=True), start=1):
        cid = f"C{i:04d}"
        if grp == "G4":
            start = month_start(next(g4_starts))
            prev_month_first = date(start.year - (start.month == 1), (start.month - 2) % 12 + 1, 1)
            signup = random_day(rng, prev_month_first, start - timedelta(days=1))
        else:
            signup = random_day(rng, EXISTING_SIGNUP_FROM, EXISTING_SIGNUP_TO)
        rows.append(
            {
                "customer_id": cid,
                "customer_name": name,
                "customer_type": ctype,
                "signup_date": signup,
                "customer_status": CustomerStatus.ACTIVE,  # 계약을 만든 뒤 다시 정한다
            }
        )
        group_of[cid] = grp
    return pd.DataFrame(rows, columns=CUSTOMER_COLUMNS), group_of


def _build_contracts(config: GenerationConfig, customers: pd.DataFrame, groups: dict[str, str]) -> pd.DataFrame:
    rng = stage_rng(config.master_seed, "contracts")
    g = config.groups
    terminations = iter(expand_by_month(g.g3_termination))
    added_starts = expand_by_month(g.g2_second_added)
    g2_ids = [cid for cid, grp in groups.items() if grp == "G2"]
    # G2 중 앞쪽은 두 번째 계약도 기간 전부터 유지, 뒤쪽 5명은 기간 중 추가 계약
    added_start_of = dict(zip(g2_ids[g.g2_second_from_start:], added_starts, strict=True))

    rows = []
    for c in customers.itertuples(index=False):
        grp = groups[c.customer_id]
        first_start = first_of_next_month(c.signup_date)
        end = month_end(next(terminations)) if grp == "G3" else None
        rows.append(_contract_row(c.customer_id, c.customer_type, first_start, end, note_prefix=""))
        if grp == "G2":
            if c.customer_id in added_start_of:
                second_start = month_start(added_start_of[c.customer_id])
            else:
                second_start = _random_month_start(rng, first_start, LAST_PRE_PERIOD_START)
            rows.append(_contract_row(c.customer_id, c.customer_type, second_start, None, note_prefix="부서별 추가 계약"))

    contracts = pd.DataFrame(rows)
    contracts.insert(0, "contract_id", [f"CT{i:05d}" for i in range(1, len(contracts) + 1)])
    contracts["plan_id"] = _assign_plans(config, contracts, rng)
    contracts["discount_pct"] = [
        int(rng.choice(ALLOWED_DISCOUNT_PCTS, p=DISCOUNT_WEIGHTS[t])) for t in contracts["customer_type"]
    ]
    contracts["contract_note"] = [
        ", ".join(x for x in (prefix, f"약정 할인 {d}%" if d else "할인 없음") if x)
        for prefix, d in zip(contracts["note_prefix"], contracts["discount_pct"], strict=True)
    ]
    contracts["contract_status"] = [
        ContractStatus.TERMINATED if (e is not None and e < config.as_of_date) else ContractStatus.ACTIVE
        for e in contracts["contract_end_date"]
    ]
    return contracts[CONTRACT_COLUMNS].reset_index(drop=True)


def _contract_row(customer_id: str, customer_type: CustomerType, start: date, end: date | None, note_prefix: str) -> dict:
    return {
        "customer_id": customer_id,
        "customer_type": customer_type,  # 요금제·할인 배정에만 쓰고 최종 컬럼에서는 뺀다
        "contract_start_date": start,
        "contract_end_date": end,
        "note_prefix": note_prefix,
    }


def _random_month_start(rng: np.random.Generator, earliest: date, latest: date) -> date:
    """earliest ~ latest 사이의 '매월 1일' 하나."""
    months = []
    d = earliest
    while d <= latest:
        months.append(d)
        d = first_of_next_month(d)
    return months[int(rng.integers(0, len(months)))]


def _assign_plans(config: GenerationConfig, contracts: pd.DataFrame, rng: np.random.Generator) -> list[PlanId]:
    """요금제별 계약 수를 정확히 맞춘다: 점수 높은 순으로 PREMIUM → STANDARD → BASIC."""
    scores = np.array([PLAN_AFFINITY[t] for t in contracts["customer_type"]]) + rng.normal(
        0, PLAN_AFFINITY_NOISE, len(contracts)
    )
    order = np.argsort(-scores, kind="stable")
    plans: list[PlanId] = [PlanId.BASIC] * len(contracts)
    n_premium = config.plan_contracts[PlanId.PREMIUM]
    n_standard = config.plan_contracts[PlanId.STANDARD]
    for rank, idx in enumerate(order):
        if rank < n_premium:
            plans[idx] = PlanId.PREMIUM
        elif rank < n_premium + n_standard:
            plans[idx] = PlanId.STANDARD
    return plans


def _set_customer_status(customers: pd.DataFrame, contracts: pd.DataFrame) -> pd.DataFrame:
    """모든 계약이 종료된 고객만 CHURNED."""
    all_terminated = contracts.groupby("customer_id")["contract_status"].agg(
        lambda s: (s == ContractStatus.TERMINATED).all()
    )
    out = customers.copy()
    out["customer_status"] = [
        CustomerStatus.CHURNED if all_terminated[cid] else CustomerStatus.ACTIVE for cid in out["customer_id"]
    ]
    return out
