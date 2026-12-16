"""S3-c 정상 청구서·청구 상세 생성 + 정답(정상 금액·계산 근거) 기록.

설계서 STEP 2 ⑦·⑧, STEP 3, 5.1 3단계, 5.7, 12.1·12.3

- 계약이 유효한 달마다 청구서 1건 → 1,250건
- 청구서 1건 = 기본료 1줄 + API 1줄 + 저장공간 1줄 → 3,750줄. 기본료도 독립된 줄이다(설계서 12.1)
- 금액은 청구 계산 엔진(billing)으로만 계산한다. 이 파일에는 계산식이 없다
- 여기서 만든 결과는 **오류 주입 전 기준 데이터(baseline)** 다. S3-d는 이 표를 고치지 않고 복사본에 주입한다.
  중복 청구 줄(R03)도 기존 줄을 바꾸지 않고 IL0003751부터 새 줄로 덧붙인다.
- 정답 초기값(gt_invoice_labels): 모든 청구서를 NORMAL, 정상 금액 = 청구 금액으로 기록한다.
  시나리오 라벨은 S3-d, 결제 관련 값은 S3-e, 이의제기 여부는 S3-f에서 채운다(그 전까지는 빈 값).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time

import pandas as pd

from billing_check.billing.calculator import PricedInvoice, reprice_from_source
from billing_check.billing.rates import BillingPeriod, Rate
from billing_check.codes import (
    CHARGE_ITEM_LINE_NO,
    USAGE_ITEMS,
    ChargeItem,
    InvoiceStatus,
    PlanId,
    ScenarioCode,
)
from billing_check.config import GenerationConfig
from billing_check.generator.master import MasterData, contracts_active_in, first_of_next_month

INVOICE_COLUMNS = [
    "invoice_id", "contract_id", "billing_period_start", "billing_period_end", "invoice_date", "due_date",
    "base_fee_amount", "usage_fee_amount", "subtotal_amount", "applied_discount_pct", "discount_amount",
    "supply_amount", "vat_amount", "total_amount", "invoice_status", "issued_at",
]
LINE_COLUMNS = [
    "line_id", "invoice_id", "line_no", "charge_item", "rate_id", "billed_qty", "applied_included_qty",
    "billable_qty", "applied_unit_price", "line_amount",
]
GT_LABEL_COLUMNS = [
    "invoice_id", "scenario_code", "expected_rule", "is_billing_error", "is_payment_error",
    "correct_supply_amount", "correct_vat_amount", "correct_total_amount", "billed_total_amount",
    "billing_error_amount", "expected_paid_amount", "actual_paid_amount", "payment_error_amount",
    "has_dispute", "calculation_basis",
]
ISSUE_TIME = time(9, 0)  # 청구서 발행 시각 (설계서 STEP 2 ⑦)
ITEM_LABEL = {ChargeItem.BASE_FEE: "기본료", ChargeItem.API_CALL: "API", ChargeItem.STORAGE: "저장공간"}


@dataclass
class InvoicingResult:
    invoices: pd.DataFrame  # 정상 청구서 1,250건 (주입 전 기준)
    invoice_lines: pd.DataFrame  # 정상 청구 상세 3,750줄 (주입 전 기준)
    gt_invoice_labels: pd.DataFrame  # 정답 초기값 1,250행 (정상 금액 + 계산 근거)


def billing_dates(period: BillingPeriod, config: GenerationConfig) -> tuple[date, date]:
    """사용월 M → (M+1월 청구일, M+1월 납부기한)"""
    next_month = first_of_next_month(period.start)
    return next_month.replace(day=config.invoice_day), next_month.replace(day=config.due_day)


def calculation_basis(priced: PricedInvoice) -> str:
    """고객·담당자가 읽을 수 있는 계산 근거 문장. 정답에 정상 금액과 함께 기록한다."""
    parts = []
    for line in priced.lines:
        label = ITEM_LABEL[line.charge_item]
        if line.charge_item == ChargeItem.BASE_FEE:
            parts.append(f"{label} {line.line_amount:,}원")
        else:
            parts.append(
                f"{label} ({line.qty:,} − {line.included_qty:,}) × {line.unit_price:,}원 = {line.line_amount:,}원"
            )
    a = priced.amount
    rate_ids = "·".join(line.rate_id or "" for line in priced.lines)
    return (
        " + ".join(parts)
        + f" → 할인 전 {a.subtotal_amount:,}원 − 할인 {a.discount_pct}% {a.discount_amount:,}원"
        + f" = 공급가액 {a.supply_amount:,}원 + 부가세 {a.vat_amount:,}원 = 합계 {a.total_amount:,}원 [요율 {rate_ids}]"
    )


def price_normal_invoices(config: GenerationConfig, master: MasterData, usage: pd.DataFrame) -> InvoicingResult:
    """원천 사용량(S3-b)과 계약·요율로 정상 청구서를 만든다. 입력 표는 읽기만 한다."""
    rates = [Rate.from_record(r) for r in master.plan_rates.to_dict("records")]
    qty = {
        (r.contract_id, r.usage_period_start, ChargeItem(r.usage_type)): int(r.quantity)
        for r in usage.itertuples(index=False)
    }

    invoice_rows, line_rows, label_rows = [], [], []
    line_seq = 0
    for month in config.usage_months:
        period = BillingPeriod.of_month(month)
        invoice_date, due_date = billing_dates(period, config)
        active = contracts_active_in(master.contracts, month).sort_values("contract_id")
        for seq, c in enumerate(active.itertuples(index=False), start=1):
            invoice_id = f"INV-{period.start:%Y%m}-{seq:05d}"
            source_usage = {item: qty[(c.contract_id, period.start, item)] for item in USAGE_ITEMS}
            priced = reprice_from_source(PlanId(c.plan_id), int(c.discount_pct), source_usage, rates, period)
            a = priced.amount

            invoice_rows.append(
                {
                    "invoice_id": invoice_id,
                    "contract_id": c.contract_id,
                    "billing_period_start": period.start,
                    "billing_period_end": period.end,
                    "invoice_date": invoice_date,
                    "due_date": due_date,
                    "base_fee_amount": a.base_fee_amount,
                    "usage_fee_amount": a.usage_fee_amount,
                    "subtotal_amount": a.subtotal_amount,
                    "applied_discount_pct": a.discount_pct,
                    "discount_amount": a.discount_amount,
                    "supply_amount": a.supply_amount,
                    "vat_amount": a.vat_amount,
                    "total_amount": a.total_amount,
                    "invoice_status": InvoiceStatus.ISSUED,
                    "issued_at": datetime.combine(invoice_date, ISSUE_TIME),
                }
            )
            for line in priced.lines:
                line_seq += 1
                line_rows.append(
                    {
                        "line_id": f"IL{line_seq:07d}",
                        "invoice_id": invoice_id,
                        "line_no": CHARGE_ITEM_LINE_NO[line.charge_item],
                        "charge_item": line.charge_item,
                        "rate_id": line.rate_id,
                        "billed_qty": line.qty,
                        "applied_included_qty": line.included_qty,
                        "billable_qty": line.billable_qty,
                        "applied_unit_price": line.unit_price,
                        "line_amount": line.line_amount,
                    }
                )
            label_rows.append(
                {
                    "invoice_id": invoice_id,
                    "scenario_code": ScenarioCode.NORMAL,
                    "expected_rule": None,
                    "is_billing_error": False,
                    "is_payment_error": None,  # S3-e에서 채움
                    "correct_supply_amount": a.supply_amount,
                    "correct_vat_amount": a.vat_amount,
                    "correct_total_amount": a.total_amount,
                    "billed_total_amount": a.total_amount,  # 주입 전이므로 청구액 = 정상액
                    "billing_error_amount": 0,
                    "expected_paid_amount": None,  # S3-e에서 채움
                    "actual_paid_amount": None,  # S3-e에서 채움
                    "payment_error_amount": None,  # S3-e에서 채움
                    "has_dispute": None,  # S3-f에서 채움
                    "calculation_basis": calculation_basis(priced),
                }
            )

    return InvoicingResult(
        invoices=pd.DataFrame(invoice_rows, columns=INVOICE_COLUMNS),
        invoice_lines=pd.DataFrame(line_rows, columns=LINE_COLUMNS),
        gt_invoice_labels=pd.DataFrame(label_rows, columns=GT_LABEL_COLUMNS),
    )
