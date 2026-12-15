"""정정 금액 계산 (설계서 3.8, S10 결정 G1·G4). DB를 쓰지 않는 순수 함수.

    정정 전 금액 = 원 청구서 금액 + 이미 승인된 정정 금액의 합   (첫 정정이면 원 청구서 금액)
    정정 후 금액 = 원천 데이터로 청구서 전체를 다시 계산한 금액
    정정 금액   = 정정 후 − 정정 전     (음수 = 감액, 양수 = 추가 청구)

공급가액·부가세·합계를 각각 같은 방식으로 계산한다. 항목 차액에 1.1을 곱하지 않는다(절사가 청구서 단위라서).
탐지의 금액 영향(청구 − 정상, 양수 = 과다)과는 부호가 반대다.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from billing_check.codes import ContractStatus, SettlementMethod


@dataclass(frozen=True)
class Amounts:
    supply: int
    vat: int
    total: int

    def __post_init__(self):
        for v in (self.supply, self.vat, self.total):
            if type(v) is not int:
                raise TypeError("금액은 정수(원)여야 합니다")
        if self.supply + self.vat != self.total:
            raise ValueError(f"공급가액 {self.supply:,} + 부가세 {self.vat:,} ≠ 합계 {self.total:,}")

    def __add__(self, other: Amounts) -> Amounts:
        return Amounts(self.supply + other.supply, self.vat + other.vat, self.total + other.total)

    def __sub__(self, other: Amounts) -> Amounts:
        return Amounts(self.supply - other.supply, self.vat - other.vat, self.total - other.total)


ZERO = Amounts(0, 0, 0)


@dataclass(frozen=True)
class CorrectionAmounts:
    before: Amounts
    after: Amounts

    @property
    def delta(self) -> Amounts:
        """정정 금액 (정정 후 − 정정 전)."""
        return self.after - self.before

    @property
    def correction_amount(self) -> int:
        return self.delta.total


def before_amounts(original: Amounts, approved_deltas: Iterable[Amounts]) -> Amounts:
    """정정 전 금액 = 원 청구서 + 이미 승인된 정정의 합. 반려·요청 중인 정정은 넣지 않는다(호출하는 쪽이 승인된 것만 넘긴다)."""
    total = original
    for d in approved_deltas:
        total = total + d
    return total


def compute(original: Amounts, approved_deltas: Iterable[Amounts], recalculated: Amounts) -> CorrectionAmounts:
    return CorrectionAmounts(before_amounts(original, approved_deltas), recalculated)


def settlement_method(correction_amount: int, contract_status: str) -> SettlementMethod:
    """증액 → 추가 청구 / 감액 → 해지 고객 환불, 유지 고객 다음 청구 차감. 어느 쪽이든 새 청구서는 만들지 않는다."""
    if correction_amount == 0:
        raise ValueError("정정 금액이 0이면 정산 방법이 없습니다")
    if correction_amount > 0:
        return SettlementMethod.ADDITIONAL_CHARGE
    if contract_status == ContractStatus.TERMINATED:
        return SettlementMethod.REFUND
    return SettlementMethod.NEXT_INVOICE_CREDIT


SETTLEMENT_NAMES = {
    SettlementMethod.NEXT_INVOICE_CREDIT: "다음 청구에서 차감",
    SettlementMethod.REFUND: "환불",
    SettlementMethod.ADDITIONAL_CHARGE: "추가 청구",
}
