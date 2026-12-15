"""청구 금액 계산 (설계서 3.1 ~ 3.5).

[항목별]
  과금 수량   = max(청구 사용량 − 무료 제공량, 0)
  항목 금액   = 과금 수량 × 단가                 (기본료는 수량 1 × 기본료)
[청구서]
  할인 전 금액 = 기본료 + 사용료
  할인 금액   = floor(할인 전 금액 × 할인율 / 100)
  공급가액    = 할인 전 금액 − 할인 금액
  부가세      = floor(공급가액 × 10 / 100)
  최종 청구액 = 공급가액 + 부가세

반올림 원칙
- 금액은 원 단위 정수만 다룬다. float을 쓰지 않는다(0.1 + 0.2 ≠ 0.3 같은 오차 때문).
- 원 미만은 버린다. 파이썬의 round()는 쓰지 않는다(round(3.5) = 4, round(2.5) = 2처럼
  짝수 쪽으로 반올림하는 '은행가 반올림'이라 버림과 결과가 다르다).
- 할인과 부가세는 청구서 단위로 한 번만 계산한다(항목별로 계산해 더하면 1~2원 달라진다).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from numbers import Integral

from billing_check.billing.rates import BillingPeriod, Rate, find_effective_rate
from billing_check.codes import CHARGE_ITEM_LINE_NO, USAGE_ITEMS, VAT_PCT, ChargeItem, PlanId


def _as_amount(value: object, name: str) -> int:
    """0 이상의 정수만 받는다. numpy 정수(pandas 값)도 받고, float·bool은 거부한다."""
    if isinstance(value, bool) or not isinstance(value, Integral):
        raise TypeError(f"{name}은(는) 정수여야 합니다 (받은 값: {value!r}, 타입 {type(value).__name__})")
    amount = int(value)
    if amount < 0:
        raise ValueError(f"{name}은(는) 0 이상이어야 합니다 (받은 값: {amount})")
    return amount


def pct_of(amount: int, pct: int) -> int:
    """amount × pct / 100 을 원 미만 버림으로 계산한다. 예) pct_of(457_425, 10) = 45_742"""
    return _as_amount(amount, "금액") * _as_amount(pct, "비율") // 100


# ---------------------------------------------------------------------------
# 항목 금액
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LineAmount:
    """청구 상세 한 줄의 계산 결과."""

    charge_item: ChargeItem
    qty: int  # 청구 사용량 (기본료는 1)
    included_qty: int  # 무료 제공량
    unit_price: int
    billable_qty: int  # 과금 수량
    line_amount: int  # 항목 금액
    rate_id: str | None = None  # 원천 데이터로 다시 계산할 때 적용한 요율


def price_line(
    charge_item: ChargeItem, qty: int, included_qty: int, unit_price: int, rate_id: str | None = None
) -> LineAmount:
    """항목 금액 = max(사용량 − 무료 제공량, 0) × 단가"""
    qty = _as_amount(qty, "사용량")
    included_qty = _as_amount(included_qty, "무료 제공량")
    unit_price = _as_amount(unit_price, "단가")
    billable_qty = max(qty - included_qty, 0)
    return LineAmount(
        charge_item=ChargeItem(charge_item),
        qty=qty,
        included_qty=included_qty,
        unit_price=unit_price,
        billable_qty=billable_qty,
        line_amount=billable_qty * unit_price,
        rate_id=rate_id,
    )


# ---------------------------------------------------------------------------
# 청구서 합계
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class InvoiceAmount:
    """청구서 헤더 금액 (invoices 테이블의 금액 컬럼과 같은 구성)."""

    base_fee_amount: int
    usage_fee_amount: int
    subtotal_amount: int  # 할인 전 금액
    discount_pct: int
    discount_amount: int
    supply_amount: int  # 공급가액
    vat_amount: int  # 부가세
    total_amount: int  # 최종 청구액


def price_invoice(lines: Iterable[LineAmount], discount_pct: int) -> InvoiceAmount:
    """청구 상세 줄들을 합산해 청구서 금액을 계산한다.

    같은 항목이 여러 줄이면(중복 청구) 그대로 모두 더한다. 실제 빌링 시스템도 그렇게 합산하므로,
    중복 여부 판단은 계산 엔진이 아니라 탐지 규칙(R03)이 맡는다.
    """
    discount_pct = _as_amount(discount_pct, "할인율")
    if discount_pct > 100:
        raise ValueError(f"할인율은 100% 이하여야 합니다 (받은 값: {discount_pct})")
    lines = list(lines)
    base = sum(line.line_amount for line in lines if line.charge_item == ChargeItem.BASE_FEE)
    usage = sum(line.line_amount for line in lines if line.charge_item != ChargeItem.BASE_FEE)
    subtotal = base + usage
    discount = pct_of(subtotal, discount_pct)
    supply = subtotal - discount
    vat = pct_of(supply, VAT_PCT)
    return InvoiceAmount(
        base_fee_amount=base,
        usage_fee_amount=usage,
        subtotal_amount=subtotal,
        discount_pct=discount_pct,
        discount_amount=discount,
        supply_amount=supply,
        vat_amount=vat,
        total_amount=supply + vat,
    )


# ---------------------------------------------------------------------------
# 원천 데이터로 다시 계산 (정상 청구 금액)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PricedInvoice:
    """원천 데이터(요율표·계약 할인율·사용량)로 계산한 '청구되어야 할' 청구서."""

    period: BillingPeriod
    plan_id: PlanId
    lines: tuple[LineAmount, ...]  # 기본료 → API → 저장공간 순서, 항목별 1줄
    amount: InvoiceAmount

    def line(self, charge_item: ChargeItem) -> LineAmount:
        return next(line for line in self.lines if line.charge_item == charge_item)


def reprice_from_source(
    plan_id: PlanId,
    discount_pct: int,
    usage: Mapping[ChargeItem, int],
    rates: Sequence[Rate],
    period: BillingPeriod,
) -> PricedInvoice:
    """요금제·계약 할인율·원천 사용량·요율표로 청구서 전체를 다시 계산한다.

    - 요율은 청구 기간에 유효한 것 1개를 찾는다(없거나 여러 개면 RateLookupError).
    - 사용량은 API_CALL, STORAGE가 모두 있어야 한다. 0이어도 값은 있어야 한다.
    - 정정 금액도 이 결과로 계산한다(항목 차액 × 1.1이 아니라 청구서 전체를 다시 계산, 설계서 3.8).
    """
    missing = [item for item in USAGE_ITEMS if item not in usage]
    if missing:
        raise KeyError(f"{period.usage_month} 원천 사용량이 없습니다: {', '.join(missing)}")

    lines = []
    for item in sorted(CHARGE_ITEM_LINE_NO, key=CHARGE_ITEM_LINE_NO.__getitem__):
        rate = find_effective_rate(rates, plan_id, item, period)
        qty = 1 if item == ChargeItem.BASE_FEE else usage[item]
        lines.append(price_line(item, qty, rate.included_qty, rate.unit_price, rate_id=rate.rate_id))

    return PricedInvoice(
        period=period,
        plan_id=PlanId(plan_id),
        lines=tuple(lines),
        amount=price_invoice(lines, discount_pct),
    )
