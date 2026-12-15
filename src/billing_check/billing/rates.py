"""요율과 청구 기간 (설계서 3.6).

- 청구 기간은 항상 한 달 전체(1일~말일)다. 일할 계산은 하지 않는다(설계서 P14).
- 적용 요율은 같은 요금제·항목에서 청구 기간 전체를 덮는 요율이며, 정확히 1개여야 한다.
  0개(요율 누락)나 2개 이상(기간 중복)이면 계산을 멈추고 오류를 낸다.
"""

from __future__ import annotations

import calendar
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date

from billing_check.codes import ChargeItem, PlanId, Unit


class RateLookupError(LookupError):
    """적용할 요율을 하나로 정할 수 없을 때."""


@dataclass(frozen=True)
class BillingPeriod:
    """청구 기간 = 사용월 한 달 전체."""

    start: date
    end: date

    @classmethod
    def of_month(cls, usage_month: str) -> BillingPeriod:
        """예) "2026-09" → 2026-09-01 ~ 2026-09-30"""
        year, month = (int(x) for x in usage_month.split("-"))
        last_day = calendar.monthrange(year, month)[1]
        return cls(date(year, month, 1), date(year, month, last_day))

    @property
    def usage_month(self) -> str:
        return f"{self.start.year:04d}-{self.start.month:02d}"


@dataclass(frozen=True)
class Rate:
    """plan_rates 테이블의 한 행."""

    rate_id: str
    plan_id: PlanId
    charge_item: ChargeItem
    unit: Unit
    unit_price: int
    included_qty: int
    effective_from: date
    effective_to: date | None  # None이면 현재까지 적용 중

    def covers(self, period: BillingPeriod) -> bool:
        """이 요율이 청구 기간 전체에 적용되는가? (effective_from ≤ 시작, 종료 ≤ effective_to)"""
        return self.effective_from <= period.start and (
            self.effective_to is None or period.end <= self.effective_to
        )

    @classmethod
    def from_record(cls, record: dict) -> Rate:
        """CSV·JSON·DB에서 읽은 딕셔너리 한 행을 Rate로 바꾼다. 날짜는 문자열이어도 된다."""

        def to_date(value: object) -> date | None:
            if value is None or value == "":
                return None
            if isinstance(value, date):
                return value
            return date.fromisoformat(str(value))

        effective_from = to_date(record["effective_from"])
        if effective_from is None:
            raise ValueError(f"{record['rate_id']}: effective_from이 비어 있습니다")
        return cls(
            rate_id=str(record["rate_id"]),
            plan_id=PlanId(record["plan_id"]),
            charge_item=ChargeItem(record["charge_item"]),
            unit=Unit(record["unit"]),
            unit_price=int(record["unit_price"]),
            included_qty=int(record["included_qty"]),
            effective_from=effective_from,
            effective_to=to_date(record["effective_to"]),
        )


def find_effective_rate(
    rates: Iterable[Rate], plan_id: PlanId, charge_item: ChargeItem, period: BillingPeriod
) -> Rate:
    """청구 기간에 적용할 요율 1개를 찾는다. 없거나 여러 개면 RateLookupError."""
    candidates = [
        r for r in rates if r.plan_id == plan_id and r.charge_item == charge_item and r.covers(period)
    ]
    if len(candidates) != 1:
        found = ", ".join(r.rate_id for r in candidates) or "없음"
        raise RateLookupError(
            f"{plan_id}/{charge_item}의 {period.usage_month} 적용 요율이 1개가 아닙니다 (찾은 요율: {found})"
        )
    return candidates[0]
