"""데이터 무결성 검사 T00~T13, T20, T22-a (설계서 STEP 6, S4).

앱 데이터 13개 표만 보고 판단한다. 정답 데이터는 읽지 않는다.

주의: 무결성 검사는 "데이터가 설계 규칙대로 만들어졌는가"를 본다. 일부러 넣은 청구 오류(요율·사용량 등)를
찾는 것은 탐지 엔진(S7)의 일이다. 예를 들어 청구 상세에 '구 요율'이 적용된 것은 오류 시나리오이지
무결성 위반이 아니므로, T11은 요율표 자체의 기간 겹침·빈틈만 검사한다.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date

import pandas as pd

from billing_check.billing.calculator import price_invoice, price_line
from billing_check.codes import (
    ChargeItem,
    ContractStatus,
    CustomerStatus,
    EntityType,
)
from billing_check.config import GenerationConfig
from billing_check.validation.loading import PRIMARY_KEYS, TABLE_SCHEMAS, VIOLATION_COLUMNS, LoadedData

FOREIGN_KEYS = [  # (자식 표, 컬럼, 부모 표, 부모 키) — 설계서 STEP 1
    ("contracts", "customer_id", "customers", "customer_id"),
    ("contracts", "plan_id", "plans", "plan_id"),
    ("plan_rates", "plan_id", "plans", "plan_id"),
    ("usage_records", "contract_id", "contracts", "contract_id"),
    ("invoices", "contract_id", "contracts", "contract_id"),
    ("invoice_lines", "invoice_id", "invoices", "invoice_id"),
    ("invoice_lines", "rate_id", "plan_rates", "rate_id"),
    ("payments", "invoice_id", "invoices", "invoice_id"),
    ("disputes", "invoice_id", "invoices", "invoice_id"),
    ("disputes", "assigned_staff_id", "staff", "staff_id"),
    ("detection_results", "invoice_id", "invoices", "invoice_id"),
    ("detection_results", "line_id", "invoice_lines", "line_id"),
    ("corrections", "invoice_id", "invoices", "invoice_id"),
    ("corrections", "dispute_id", "disputes", "dispute_id"),
    ("corrections", "detection_id", "detection_results", "detection_id"),
    ("corrections", "requested_by", "staff", "staff_id"),
    ("corrections", "approved_by", "staff", "staff_id"),
    ("status_history", "changed_by", "staff", "staff_id"),
]
HISTORY_TARGETS = {  # status_history.entity_type → (표, 키) (T05)
    EntityType.DISPUTE: ("disputes", "dispute_id"),
    EntityType.DETECTION: ("detection_results", "detection_id"),
    EntityType.CORRECTION: ("corrections", "correction_id"),
}


@dataclass(frozen=True)
class IntegrityContext:
    as_of_date: date
    usage_months: tuple[str, ...]
    expected_counts: dict[str, int]  # 표 이름 → 기준 행 수 (T20)
    expected_monthly_invoices: dict[str, int]

    @classmethod
    def from_config(cls, config: GenerationConfig) -> IntegrityContext:
        e = config.expected
        return cls(
            as_of_date=config.as_of_date,
            usage_months=config.usage_months,
            expected_counts={"customers": e.customers, "contracts": e.contracts, "invoices": e.invoices,
                             "invoice_lines": e.invoice_lines, "usage_records": e.usage_records},
            expected_monthly_invoices=dict(e.monthly_invoices),
        )


@dataclass(frozen=True)
class CheckResult:
    code: str
    title: str
    violations: pd.DataFrame

    @property
    def passed(self) -> bool:
        return self.violations.empty


def _v(code: str, table: str, row_id, column: str, value, message: str) -> dict:
    return {"check": code, "table": table, "row_id": "" if row_id is None else str(row_id), "column": column,
            "value": "" if value is None else str(value), "message": message}


def _frame(rows: list[dict]) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=VIOLATION_COLUMNS)


def _month_bounds(month: str) -> tuple[date, date]:
    y, m = (int(x) for x in month.split("-"))
    return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])


def _active(start, end, month_start: date, month_end: date) -> bool:
    return start is not None and start <= month_start and (end is None or month_end <= end)


# ---------------------------------------------------------------------------
# 검사
# ---------------------------------------------------------------------------


def t01_primary_keys(t: dict[str, pd.DataFrame], _ctx) -> list[dict]:
    rows = []
    for name, pk in PRIMARY_KEYS.items():
        col = t[name][pk]
        for rid in col[col.isna()].index:
            rows.append(_v("T01", name, f"(행 {rid + 2})", pk, "", "PK가 비어 있습니다"))
        for rid in col[col.notna() & col.duplicated(keep=False)].unique():
            rows.append(_v("T01", name, rid, pk, rid, "PK가 중복되었습니다"))
    return rows


def t02_usage_unique(t, _ctx) -> list[dict]:
    u = t["usage_records"]
    key = ["contract_id", "usage_type", "usage_period_start"]
    dup = u[u.duplicated(key, keep=False)]
    return [_v("T02", "usage_records", r.usage_id, ",".join(key), f"{r.contract_id}/{r.usage_type}/{r.usage_period_start}",
               "같은 계약·유형·사용월의 사용량이 2행 이상입니다") for r in dup.itertuples()]


def t03_invoice_unique(t, _ctx) -> list[dict]:
    inv = t["invoices"]
    dup = inv[inv.duplicated(["contract_id", "billing_period_start"], keep=False)]
    return [_v("T03", "invoices", r.invoice_id, "contract_id,billing_period_start", f"{r.contract_id}/{r.billing_period_start}",
               "같은 계약·청구월에 청구서가 2건 이상입니다") for r in dup.itertuples()]


def t04_foreign_keys(t, _ctx) -> list[dict]:
    rows = []
    for child, col, parent, key in FOREIGN_KEYS:
        values = t[child][col]
        parents = set(t[parent][key].dropna())
        bad = t[child][values.notna() & ~values.isin(parents)]
        pk = PRIMARY_KEYS[child]
        rows += [_v("T04", child, r[pk], col, r[col], f"{parent}.{key}에 없는 값입니다") for _, r in bad.iterrows()]
    return rows


def t05_history_targets(t, _ctx) -> list[dict]:
    rows = []
    for r in t["status_history"].itertuples():
        target = HISTORY_TARGETS.get(r.entity_type)
        if target is None:
            rows.append(_v("T05", "status_history", r.history_id, "entity_type", r.entity_type, "알 수 없는 대상 종류입니다"))
        elif r.entity_id not in set(t[target[0]][target[1]]):
            rows.append(_v("T05", "status_history", r.history_id, "entity_id", r.entity_id, f"{target[0]}에 없는 대상입니다"))
    return rows


def t06_correction_dispute_invoice(t, _ctx) -> list[dict]:
    disputes = t["disputes"].set_index("dispute_id")["invoice_id"]
    rows = []
    for r in t["corrections"].itertuples():
        if r.dispute_id is not None and r.dispute_id in disputes.index and disputes[r.dispute_id] != r.invoice_id:
            rows.append(_v("T06", "corrections", r.correction_id, "dispute_id", r.dispute_id,
                           f"이의제기의 청구서({disputes[r.dispute_id]})와 정정 대상 청구서({r.invoice_id})가 다릅니다"))
    return rows


def t07_status_consistency(t, ctx: IntegrityContext) -> list[dict]:
    rows = []
    contracts = t["contracts"]
    for r in contracts.itertuples():
        ended = r.contract_end_date is not None and r.contract_end_date < ctx.as_of_date
        expected = ContractStatus.TERMINATED if ended else ContractStatus.ACTIVE
        if r.contract_status != expected:
            rows.append(_v("T07", "contracts", r.contract_id, "contract_status", r.contract_status,
                           f"종료일({r.contract_end_date})과 기준일로 보면 {expected}여야 합니다"))
    active = set(contracts.loc[contracts["contract_status"] == ContractStatus.ACTIVE, "customer_id"])
    has_contract = set(contracts["customer_id"])
    for r in t["customers"].itertuples():
        if r.customer_status == CustomerStatus.CHURNED and r.customer_id in active:
            rows.append(_v("T07", "customers", r.customer_id, "customer_status", r.customer_status, "해지 고객에게 활성 계약이 있습니다"))
        if r.customer_status == CustomerStatus.ACTIVE and r.customer_id in has_contract and r.customer_id not in active:
            rows.append(_v("T07", "customers", r.customer_id, "customer_status", r.customer_status, "모든 계약이 종료되었는데 활성 고객입니다"))
    return rows


def t08_invoice_within_contract(t, _ctx) -> list[dict]:
    c = t["contracts"].set_index("contract_id")
    rows = []
    for r in t["invoices"].itertuples():
        if r.contract_id not in c.index:
            continue  # FK 문제는 T04
        start, end = c.at[r.contract_id, "contract_start_date"], c.at[r.contract_id, "contract_end_date"]
        if not _active(start, end, r.billing_period_start, r.billing_period_end):
            rows.append(_v("T08", "invoices", r.invoice_id, "billing_period_start", r.billing_period_start,
                           f"청구 기간이 계약 기간({start} ~ {end or '유지'}) 밖입니다"))
    return rows


def t09_invoice_every_active_month(t, ctx: IntegrityContext) -> list[dict]:
    billed = t["invoices"].groupby(["contract_id", "billing_period_start"]).size()
    rows = []
    for month in ctx.usage_months:
        ms, me = _month_bounds(month)
        for r in t["contracts"].itertuples():
            if _active(r.contract_start_date, r.contract_end_date, ms, me):
                n = int(billed.get((r.contract_id, ms), 0))
                if n != 1:
                    rows.append(_v("T09", "invoices", r.contract_id, "billing_period_start", month,
                                   f"유효한 계약-월의 청구서가 {n}건입니다(정확히 1건이어야 함)"))
    return rows


def t10_usage_period(t, _ctx) -> list[dict]:
    c = t["contracts"].set_index("contract_id")
    rows = []
    for r in t["usage_records"].itertuples():
        start, end = r.usage_period_start, r.usage_period_end
        if start is None or end is None:
            continue  # 형식 문제는 T00
        if start.day != 1 or end != date(start.year, start.month, calendar.monthrange(start.year, start.month)[1]):
            rows.append(_v("T10", "usage_records", r.usage_id, "usage_period_end", end, "사용 기간이 한 달 전체(1일~말일)가 아닙니다"))
        elif r.contract_id in c.index and not _active(c.at[r.contract_id, "contract_start_date"], c.at[r.contract_id, "contract_end_date"], start, end):
            rows.append(_v("T10", "usage_records", r.usage_id, "usage_period_start", start, "사용 기간이 계약 기간 밖입니다"))
    return rows


def t11_rate_periods(t, ctx: IntegrityContext) -> list[dict]:
    """요율표: 같은 (요금제, 항목)의 적용 기간이 겹치지 않고, 데이터 기간의 모든 달에 정확히 1개."""
    rates = t["plan_rates"]
    rows = []
    for (plan, item), g in rates.groupby(["plan_id", "charge_item"]):
        for month in ctx.usage_months:
            ms, me = _month_bounds(month)
            covering = [r.rate_id for r in g.itertuples() if _active(r.effective_from, r.effective_to, ms, me)]
            if len(covering) != 1:
                rows.append(_v("T11", "plan_rates", ",".join(covering) or "-", "effective_from", f"{plan}/{item}/{month}",
                               f"{month}에 적용 요율이 {len(covering)}개입니다(정확히 1개여야 함)"))
    return rows


def t12_date_order(t, ctx: IntegrityContext) -> list[dict]:
    """청구일 < 납부기한, 결제일 ≥ 청구일, 기준일 이후 날짜 없음(납부기한 제외 — 10월분은 기준일 뒤가 정상)."""
    rows = []
    inv = t["invoices"].set_index("invoice_id")
    for r in t["invoices"].itertuples():
        if not r.invoice_date < r.due_date:
            rows.append(_v("T12", "invoices", r.invoice_id, "due_date", r.due_date, "납부기한이 청구일보다 늦지 않습니다"))
        if r.invoice_date > ctx.as_of_date or r.issued_at.date() > ctx.as_of_date:
            rows.append(_v("T12", "invoices", r.invoice_id, "invoice_date", r.invoice_date, "청구일이 기준일 이후입니다"))
    for r in t["payments"].itertuples():
        if r.invoice_id in inv.index and r.payment_date < inv.at[r.invoice_id, "invoice_date"]:
            rows.append(_v("T12", "payments", r.payment_id, "payment_date", r.payment_date, "결제일이 청구일보다 빠릅니다"))
        if r.payment_date > ctx.as_of_date:
            rows.append(_v("T12", "payments", r.payment_id, "payment_date", r.payment_date, "결제일이 기준일 이후입니다"))
    for r in t["disputes"].itertuples():
        if r.invoice_id in inv.index and r.received_at.date() <= inv.at[r.invoice_id, "invoice_date"]:
            rows.append(_v("T12", "disputes", r.dispute_id, "received_at", r.received_at, "청구일 이전에 접수되었습니다"))
        if r.received_at.date() > ctx.as_of_date:
            rows.append(_v("T12", "disputes", r.dispute_id, "received_at", r.received_at, "접수일이 기준일 이후입니다"))
    for name, col, pk in (("usage_records", "collected_at", "usage_id"), ("status_history", "changed_at", "history_id")):
        for _, r in t[name].iterrows():
            if r[col] is not None and r[col].date() > ctx.as_of_date:
                rows.append(_v("T12", name, r[pk], col, r[col], "기준일 이후의 일시입니다"))
    return rows


def t13_invoice_arithmetic(t, _ctx) -> list[dict]:
    """청구 상세 산식과, 청구서 헤더 = 청구 상세 합계 + 할인·부가세 공식 (설계서 3.2)."""
    rows = []
    lines_by_invoice: dict[str, list] = {}
    for r in t["invoice_lines"].itertuples():
        priced = price_line(ChargeItem(r.charge_item), r.billed_qty, r.applied_included_qty, r.applied_unit_price)
        if (priced.billable_qty, priced.line_amount) != (r.billable_qty, r.line_amount):
            rows.append(_v("T13", "invoice_lines", r.line_id, "line_amount", r.line_amount,
                           f"항목 금액 산식과 다릅니다(계산값 {priced.line_amount:,})"))
        lines_by_invoice.setdefault(r.invoice_id, []).append(priced)
    fields = ["base_fee_amount", "usage_fee_amount", "subtotal_amount", "discount_amount", "supply_amount",
              "vat_amount", "total_amount"]
    for r in t["invoices"].itertuples():
        amount = price_invoice(lines_by_invoice.get(r.invoice_id, []), r.applied_discount_pct)
        for f in fields:
            if getattr(amount, f) != getattr(r, f):
                rows.append(_v("T13", "invoices", r.invoice_id, f, getattr(r, f),
                               f"청구 상세로 계산한 값({getattr(amount, f):,})과 다릅니다"))
    return rows


def t20_scale(t, ctx: IntegrityContext) -> list[dict]:
    rows = []
    for name, n in ctx.expected_counts.items():
        if len(t[name]) != n:
            rows.append(_v("T20", name, "", "", len(t[name]), f"행 수가 기준값 {n:,}과 다릅니다"))
    monthly = t["invoices"]["billing_period_start"].map(lambda d: f"{d:%Y-%m}").value_counts().to_dict()
    for month, n in ctx.expected_monthly_invoices.items():
        if monthly.get(month, 0) != n:
            rows.append(_v("T20", "invoices", month, "billing_period_start", monthly.get(month, 0),
                           f"{month} 청구서 수가 기준값 {n}과 다릅니다"))
    return rows


CHECKS = [
    ("T01", "PK 중복·빈 값 없음", t01_primary_keys),
    ("T02", "사용량 (계약·유형·월) 중복 없음", t02_usage_unique),
    ("T03", "청구서 (계약·청구월) 중복 없음", t03_invoice_unique),
    ("T04", "FK 참조 무결성", t04_foreign_keys),
    ("T05", "처리 이력 대상 존재", t05_history_targets),
    ("T06", "정정과 이의제기의 청구서 일치", t06_correction_dispute_invoice),
    ("T07", "고객·계약 상태 일관성", t07_status_consistency),
    ("T08", "청구 기간이 계약 기간 안", t08_invoice_within_contract),
    ("T09", "유효 계약-월마다 청구서 1건", t09_invoice_every_active_month),
    ("T10", "사용 기간 = 계약 기간 안의 한 달", t10_usage_period),
    ("T11", "요율 적용 기간 겹침·빈틈 없음", t11_rate_periods),
    ("T12", "날짜 순서와 기준일", t12_date_order),
    ("T13", "청구서 금액 산식 일관성", t13_invoice_arithmetic),
    ("T20", "규모 기준값", t20_scale),
]


def run_integrity_checks(data: LoadedData, ctx: IntegrityContext) -> list[CheckResult]:
    """T00(형식)·T22-a(설계 외 표)는 읽기 단계의 결과를 쓰고, 나머지는 타입이 맞춰진 표로 검사한다."""
    fv = data.format_violations
    results = [
        CheckResult("T00", "CSV 형식·컬럼 = 설계", fv[fv["check"] == "T00"].reset_index(drop=True)),
        CheckResult("T22-a", "앱 데이터에 설계 외 표 없음 (설계 외 컬럼은 T00)", fv[fv["check"] == "T22-a"].reset_index(drop=True)),
    ]
    if not results[0].passed:
        # 형식이 깨진 표로 나머지 검사를 돌리면 잘못된 결과가 나올 수 있다 → 형식부터 고치게 한다
        return results
    for code, title, fn in CHECKS:
        results.append(CheckResult(code, title, _frame(fn(data.tables, ctx))))
    return results


def expected_tables() -> list[str]:
    return list(TABLE_SCHEMAS)
