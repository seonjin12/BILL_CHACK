"""탐지 규칙이 함께 쓰는 입력 묶음과 '청구서별 재계산 보기'.

- 받는 표는 INPUT_TABLES 6개뿐이다. 그 밖의 표(이의제기·정정·탐지 결과)나 정답 데이터는 넘겨도 버린다.
- 청구서마다 원천 데이터(계약 할인율·유효 요율·원천 사용량)로 청구서 전체를 한 번 다시 계산해 두고,
  금액 영향 = 청구액 − 재계산 금액을 청구서당 **한 번만** 계산한다 (설계서 4.1 원칙 4).
- 유효 요율이나 원천 사용량이 없으면 조용히 건너뛰지 않고 멈춘다 (결정 D9).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from functools import cached_property
from typing import Any

import pandas as pd

from billing_check.billing.calculator import PricedInvoice, reprice_from_source
from billing_check.billing.rates import BillingPeriod, Rate, RateLookupError
from billing_check.codes import USAGE_ITEMS, ChargeItem, PlanId
from billing_check.reconciliation.payment_status import reconcile

INPUT_TABLES = ("contracts", "plan_rates", "usage_records", "invoices", "invoice_lines", "payments")


class DetectionInputError(ValueError):
    """탐지에 쓸 수 없는 입력 (빠진 표, 유효 요율 없음, 원천 사용량 없음 등)."""


def _records(df: pd.DataFrame) -> list[dict[str, Any]]:
    out = []
    for rec in df.to_dict("records"):
        out.append({k: (None if v is pd.NA or (isinstance(v, float) and pd.isna(v)) else v) for k, v in rec.items()})
    return out


def _int(v) -> int:
    return int(v)


@dataclass(frozen=True)
class InvoiceView:
    """청구서 1건을 원천 데이터 기준으로 다시 본 것."""

    invoice: dict[str, Any]
    contract: dict[str, Any]
    lines: tuple[dict[str, Any], ...]  # line_no 순
    period: BillingPeriod
    plan_id: PlanId
    source_usage: dict[ChargeItem, dict[str, Any]]  # 원천 사용량 행 (usage_id, quantity, collected_at ...)
    priced: PricedInvoice  # 원천 데이터로 다시 계산한 '청구되어야 할' 청구서

    @property
    def invoice_id(self) -> str:
        return self.invoice["invoice_id"]

    @property
    def billed_total(self) -> int:
        return _int(self.invoice["total_amount"])

    @property
    def recalculated_total(self) -> int:
        return self.priced.amount.total_amount

    @property
    def impact(self) -> int:
        """청구액 − 재계산 금액. 양수 = 과다 청구, 음수 = 과소 청구."""
        return self.billed_total - self.recalculated_total

    def amounts(self) -> dict[str, int]:
        """근거에 넣을 청구액·재계산 금액."""
        return {"billed_total": self.billed_total, "recalculated_total": self.recalculated_total,
                "impact_amount": self.impact}


class DetectionData:
    """규칙들이 함께 읽는 입력. 계산 결과는 한 번만 만들어 재사용한다(읽기 전용)."""

    def __init__(self, tables: dict[str, pd.DataFrame], as_of_date: date):
        missing = [t for t in INPUT_TABLES if t not in tables]
        if missing:
            raise DetectionInputError(f"탐지에 필요한 표가 없습니다: {', '.join(missing)}")
        self.tables = {t: tables[t] for t in INPUT_TABLES}  # 그 밖의 표는 받지 않는다
        self.as_of_date = as_of_date

    @cached_property
    def rates(self) -> list[Rate]:
        return [Rate.from_record(r) for r in _records(self.tables["plan_rates"])]

    @cached_property
    def rates_by_id(self) -> dict[str, Rate]:
        return {r.rate_id: r for r in self.rates}

    @cached_property
    def contracts(self) -> dict[str, dict[str, Any]]:
        return {r["contract_id"]: r for r in _records(self.tables["contracts"])}

    @cached_property
    def usage(self) -> dict[tuple[str, str, date], dict[str, Any]]:
        return {(r["contract_id"], r["usage_type"], r["usage_period_start"]): r for r in _records(self.tables["usage_records"])}

    @cached_property
    def invoices(self) -> list[dict[str, Any]]:
        return sorted(_records(self.tables["invoices"]), key=lambda r: r["invoice_id"])

    @cached_property
    def lines_by_invoice(self) -> dict[str, tuple[dict[str, Any], ...]]:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for r in _records(self.tables["invoice_lines"]):
            grouped.setdefault(r["invoice_id"], []).append(r)
        return {k: tuple(sorted(v, key=lambda r: _int(r["line_no"]))) for k, v in grouped.items()}

    @cached_property
    def views(self) -> dict[str, InvoiceView]:
        out = {}
        for inv in self.invoices:
            iid = inv["invoice_id"]
            contract = self.contracts.get(inv["contract_id"])
            if contract is None:
                raise DetectionInputError(f"{iid}: 계약 {inv['contract_id']}이(가) 없습니다")
            period = BillingPeriod(inv["billing_period_start"], inv["billing_period_end"])
            plan = PlanId(contract["plan_id"])
            source = {}
            for item in USAGE_ITEMS:
                rec = self.usage.get((inv["contract_id"], item.value, period.start))
                if rec is None:
                    raise DetectionInputError(f"{iid}: {period.usage_month} {item} 원천 사용량이 없습니다")
                source[item] = rec
            try:
                priced = reprice_from_source(plan, _int(contract["discount_pct"]),
                                             {k: _int(v["quantity"]) for k, v in source.items()}, self.rates, period)
            except RateLookupError as exc:
                raise DetectionInputError(f"{iid}: 유효 요율을 찾을 수 없습니다 — {exc}") from exc
            out[iid] = InvoiceView(inv, contract, self.lines_by_invoice.get(iid, ()), period, plan, source, priced)
        return out

    @cached_property
    def payments_by_invoice(self) -> dict[str, tuple[dict[str, Any], ...]]:
        """청구서별 결제 (결제일·결제 번호 순, 모든 상태)."""
        grouped: dict[str, list[dict[str, Any]]] = {}
        for r in _records(self.tables["payments"]):
            grouped.setdefault(r["invoice_id"], []).append(r)
        return {k: tuple(sorted(v, key=lambda r: (r["payment_date"], r["payment_id"]))) for k, v in grouped.items()}

    @cached_property
    def reconciliation(self) -> dict[str, dict[str, Any]]:
        """S6 정산·대사 결과 (청구서별 수납 상태). R05·R06이 그대로 쓴다."""
        result = reconcile(self.tables["invoices"], self.tables["payments"], self.as_of_date)
        return {r["invoice_id"]: r for r in _records(result)}

    @cached_property
    def invoice_by_contract_month(self) -> dict[tuple[str, date], dict[str, Any]]:
        """(계약, 청구 기간 시작일) → 청구서. R07이 전월 청구서를 찾을 때 쓴다."""
        return {(r["contract_id"], r["billing_period_start"]): r for r in self.invoices}
