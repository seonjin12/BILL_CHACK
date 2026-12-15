"""S10 정정 금액 계산 (설계서 3.8) — DB를 쓰지 않는 순수 함수 테스트."""

from datetime import date

import pytest
from detection_world import World

from billing_check.billing.rates import BillingPeriod
from billing_check.codes import SettlementMethod
from billing_check.corrections.amounts import ZERO, Amounts, before_amounts, compute, settlement_method
from billing_check.detection.data import DetectionData

AS_OF = date(2026, 11, 20)


def test_design_example_3_8(example, hand_examples):
    """요율 오류 정정: 634,194 → 503,167 = −131,027원 (공급가액 −119,115, 부가세 −11,912). 탐지 금액 영향과 부호만 반대."""
    ex = example("3.8")
    world = World(hand_examples["rate_card"])
    src = ex["source"]
    iid = world.add_invoice(src["plan_id"], src["discount_pct"], src["usage_month"], src["usage"],
                            billed_lines=ex["billed"]["lines"])
    view = DetectionData(world.tables(), AS_OF).views[iid]
    inv = next(r for r in world.rows["invoices"] if r["invoice_id"] == iid)
    original = Amounts(inv["supply_amount"], inv["vat_amount"], inv["total_amount"])
    a = view.priced.amount
    c = compute(original, [], Amounts(a.supply_amount, a.vat_amount, a.total_amount))
    assert c.before == Amounts(576_540, 57_654, 634_194)
    assert c.after == Amounts(457_425, 45_742, 503_167)
    assert c.delta == Amounts(-119_115, -11_912, -131_027) == Amounts(**{k: v for k, v in zip(
        ("supply", "vat", "total"), (ex["correction"]["supply"], ex["correction"]["vat"], ex["correction"]["total"]),
        strict=True)})
    assert c.correction_amount == -ex["impact_amount"] == -view.impact
    # 항목 차액 × 0.9 × 1.1 방식(131,026.5)과 다르다 — 청구서 전체를 다시 계산해서 뺀다
    assert (529_400 - 397_050) * 0.9 * 1.1 != 131_027


def test_second_correction_uses_approved_first():
    """두 번째 정정의 '정정 전 금액' = 원 청구서 + 승인된 첫 정정. 이미 맞춰졌으면 정정 금액 0."""
    original = Amounts(576_540, 57_654, 634_194)
    first = compute(original, [], Amounts(457_425, 45_742, 503_167))
    assert before_amounts(original, [first.delta]) == first.after
    assert compute(original, [first.delta], first.after).correction_amount == 0
    # 원천 데이터가 다시 바뀌어 정상 금액이 달라진 경우: 첫 정정이 반영된 금액에서 출발
    second = compute(original, [first.delta], Amounts(460_000, 46_000, 506_000))
    assert second.before == Amounts(457_425, 45_742, 503_167)
    assert second.delta == Amounts(2_575, 258, 2_833)
    # 반려된 정정은 넘기지 않으므로 반영되지 않는다
    assert compute(original, [], Amounts(460_000, 46_000, 506_000)).before == original


def test_several_approved_corrections_sum():
    original = Amounts(1_000, 100, 1_100)
    deltas = [Amounts(-100, -10, -110), Amounts(50, 5, 55)]
    assert before_amounts(original, deltas) == Amounts(950, 95, 1_045)
    assert before_amounts(original, []) == original and original + ZERO == original


def test_amounts_validation():
    with pytest.raises(ValueError, match="합계"):
        Amounts(100, 10, 111)
    with pytest.raises(TypeError):
        Amounts(100.0, 10, 110)


@pytest.mark.parametrize(("amount", "status", "method"), [
    (-131_027, "ACTIVE", SettlementMethod.NEXT_INVOICE_CREDIT),
    (-131_027, "TERMINATED", SettlementMethod.REFUND),
    (15_750, "ACTIVE", SettlementMethod.ADDITIONAL_CHARGE),
    (15_750, "TERMINATED", SettlementMethod.ADDITIONAL_CHARGE),
])
def test_settlement_method(amount, status, method):
    assert settlement_method(amount, status) is method


def test_settlement_method_zero():
    with pytest.raises(ValueError):
        settlement_method(0, "ACTIVE")


def test_undercharge_is_positive(hand_examples):
    """할인 과다(과소 청구) → 정정 금액 양수(추가 청구)."""
    world = World(hand_examples["rate_card"])
    iid = world.add_invoice("BASIC", 0, "2026-08", {"API_CALL": 25000, "STORAGE": 12}, billed_discount_pct=10)
    view = DetectionData(world.tables(), AS_OF).views[iid]
    inv = next(r for r in world.rows["invoices"] if r["invoice_id"] == iid)
    a = view.priced.amount
    c = compute(Amounts(inv["supply_amount"], inv["vat_amount"], inv["total_amount"]), [],
                Amounts(a.supply_amount, a.vat_amount, a.total_amount))
    assert c.correction_amount == 116_600 - inv["total_amount"] > 0
    assert settlement_method(c.correction_amount, "ACTIVE") is SettlementMethod.ADDITIONAL_CHARGE
    assert BillingPeriod.of_month("2026-08") == view.period
