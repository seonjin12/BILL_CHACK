"""청구 금액 계산 엔진.

핵심은 TestHandExamples: 설계서에 사람이 손으로 계산해 적은 숫자와 원 단위까지 같은지 본다(T16).
생성기와 탐지 엔진이 같은 계산 엔진을 쓰기 때문에, 엔진이 틀리면 둘 다 똑같이 틀려 버린다.
그래서 코드가 아닌 '사람이 계산한 숫자'와 비교하는 이 테스트가 마지막 안전장치다.
"""

import numpy as np
import pytest

from billing_check.billing.calculator import (
    LineAmount,
    pct_of,
    price_invoice,
    price_line,
    reprice_from_source,
)
from billing_check.billing.rates import BillingPeriod, RateLookupError
from billing_check.codes import ChargeItem, PlanId

FIELD = {  # 예시 JSON 키 → InvoiceAmount 속성
    "base_fee": "base_fee_amount",
    "usage_fee": "usage_fee_amount",
    "subtotal": "subtotal_amount",
    "discount": "discount_amount",
    "supply": "supply_amount",
    "vat": "vat_amount",
    "total": "total_amount",
}


def reprice(source: dict, rate_card):
    return reprice_from_source(
        plan_id=PlanId(source["plan_id"]),
        discount_pct=source["discount_pct"],
        usage={ChargeItem(k): v for k, v in source["usage"].items()},
        rates=rate_card,
        period=BillingPeriod.of_month(source["usage_month"]),
    )


def price_billed(billed: dict):
    lines = [price_line(ChargeItem(x["charge_item"]), x["qty"], x["included_qty"], x["unit_price"]) for x in billed["lines"]]
    return lines, price_invoice(lines, billed["discount_pct"])


def assert_amounts(actual, expected: dict):
    for key, attr in FIELD.items():
        if key in expected:
            assert getattr(actual, attr) == expected[key], f"{key}: {getattr(actual, attr)} ≠ {expected[key]}"


class TestHandExamples:
    @pytest.mark.parametrize("example_id", ["3.3", "3.8", "4.3", "4.4", "4.5", "4.7", "4.8"])
    def test_correct_amount_from_source(self, example, rate_card, example_id):
        ex = example(example_id)
        priced = reprice(ex["source"], rate_card)
        assert_amounts(priced.amount, ex["correct"])
        for item, amount in ex["correct"].get("line_amounts", {}).items():
            assert priced.line(ChargeItem(item)).line_amount == amount, item
        for item, qty in ex["correct"].get("billable_qty", {}).items():
            assert priced.line(ChargeItem(item)).billable_qty == qty, item
        for item, rate_id in ex["correct"].get("rate_ids", {}).items():
            assert priced.line(ChargeItem(item)).rate_id == rate_id, item

    @pytest.mark.parametrize("example_id", ["3.8", "4.3", "4.4", "4.5"])
    def test_billed_amount_and_impact(self, example, rate_card, example_id):
        # 잘못된 입력(구 단가, 2배 사용량, 중복 줄, 과다 할인율)으로 '올바르게 계산'한 청구액
        ex = example(example_id)
        lines, billed = price_billed(ex["billed"])
        assert_amounts(billed, ex["billed"])
        for item, amount in ex["billed"].get("line_amounts", {}).items():
            assert next(line for line in lines if line.charge_item == item).line_amount == amount
        correct = reprice(ex["source"], rate_card).amount
        # 금액 영향 = 청구액 − 정상액 (양수 과다, 음수 과소)
        assert billed.total_amount - correct.total_amount == ex["impact_amount"]

    def test_correction_3_8_recomputes_whole_invoice(self, example, rate_card):
        ex = example("3.8")
        _, before = price_billed(ex["billed"])
        after = reprice(ex["source"], rate_card).amount
        assert after.supply_amount - before.supply_amount == ex["correction"]["supply"]  # −119,115
        assert after.vat_amount - before.vat_amount == ex["correction"]["vat"]  # −11,912
        assert after.total_amount - before.total_amount == ex["correction"]["total"]  # −131,027
        # 항목 차액에 (1 − 할인율) × 1.1을 곱하는 '지름길'은 131,026.5원으로 1원 어긋난다
        shortcut = (529_400 - 397_050) * 0.9 * 1.1
        assert shortcut != -ex["correction"]["total"]

    def test_discount_difference_4_5(self, example):
        ex = example("4.5")
        _, billed = price_billed(ex["billed"])
        assert billed.discount_amount - ex["correct"]["discount"] == ex["discount_difference"]  # 48,900

    def test_spike_4_8(self, example, rate_card):
        ex = example("4.8")
        prev = reprice(ex["previous"]["source"], rate_card).amount.total_amount
        cur = reprice(ex["source"], rate_card).amount.total_amount
        assert prev == ex["previous"]["correct"]["total"]  # 209,000
        assert cur - prev == ex["increase"]  # 598,400
        assert cur * 100 // prev == ex["ratio_pct_floor"]  # 전월의 386%
        api_prev = ex["previous"]["source"]["usage"]["API_CALL"]
        api_cur = ex["source"]["usage"]["API_CALL"]
        assert (api_cur - api_prev) * 100 // api_prev == ex["api_change_pct"]  # +225%


class TestRounding:
    def test_vat_floor_example_from_design(self):
        assert pct_of(457_425, 10) == 45_742  # 45,742.5 → 45,742

    def test_floor_is_not_bankers_rounding(self):
        # 3.5원: round()는 4, 버림은 3. 우리는 버림
        assert pct_of(35, 10) == 3
        assert round(35 * 10 / 100) == 4

    def test_vat_half_won_case_that_round_gets_wrong(self):
        # 설계서 예시의 45,742.5원은 round()도 우연히 45,742(짝수)가 되어 버림과 구분되지 않는다.
        # 45,743.5원은 round()가 45,744로 올리므로, 버림(45,743)과 확실히 갈린다.
        assert pct_of(457_435, 10) == 45_743
        assert round(457_435 * 10 / 100) == 45_744
        amount = price_invoice([price_line(ChargeItem.BASE_FEE, 1, 0, 457_435)], 0)
        assert (amount.vat_amount, amount.total_amount) == (45_743, 503_178)

    def test_discount_and_vat_are_computed_once_per_invoice(self):
        # 항목별로 버림하면 1 + 1 = 2원, 청구서 단위로 하면 floor(30 × 10%) = 3원 → 결과가 다르다
        lines = [price_line(ChargeItem.API_CALL, 15, 0, 1), price_line(ChargeItem.STORAGE, 15, 0, 1)]
        assert price_invoice(lines, 10).discount_amount == 3
        assert sum(pct_of(line.line_amount, 10) for line in lines) == 2


class TestEdgeCases:
    def test_usage_below_included_qty_is_zero(self):
        line = price_line(ChargeItem.STORAGE, 40, 50, 400)
        assert (line.billable_qty, line.line_amount) == (0, 0)

    def test_usage_exactly_included_qty_is_zero(self):
        assert price_line(ChargeItem.API_CALL, 50_000, 50_000, 3).line_amount == 0

    def test_zero_usage_month_bills_base_fee_only(self, rate_card):
        priced = reprice_from_source(
            PlanId.BASIC, 0, {ChargeItem.API_CALL: 0, ChargeItem.STORAGE: 0}, rate_card, BillingPeriod.of_month("2026-09")
        )
        assert priced.amount.base_fee_amount == 30_000
        assert priced.amount.usage_fee_amount == 0
        assert priced.amount.total_amount == 33_000

    def test_lines_are_in_line_no_order_one_per_item(self, rate_card, example):
        priced = reprice(example("3.3")["source"], rate_card)
        assert [line.charge_item for line in priced.lines] == [ChargeItem.BASE_FEE, ChargeItem.API_CALL, ChargeItem.STORAGE]

    def test_missing_usage_raises(self, rate_card):
        with pytest.raises(KeyError, match="STORAGE"):
            reprice_from_source(PlanId.BASIC, 0, {ChargeItem.API_CALL: 1}, rate_card, BillingPeriod.of_month("2026-09"))

    def test_missing_rate_raises(self, rate_card):
        with pytest.raises(RateLookupError):
            reprice_from_source(
                PlanId.BASIC, 0, {ChargeItem.API_CALL: 1, ChargeItem.STORAGE: 1}, rate_card, BillingPeriod.of_month("2023-12")
            )

    def test_full_discount(self):
        amount = price_invoice([price_line(ChargeItem.BASE_FEE, 1, 0, 30_000)], 100)
        assert (amount.supply_amount, amount.vat_amount, amount.total_amount) == (0, 0, 0)


class TestInputValidation:
    def test_numpy_integers_from_pandas_are_accepted(self):
        line = price_line(ChargeItem.API_CALL, np.int64(25_000), np.int64(10_000), np.int64(5))
        assert line.line_amount == 75_000
        assert type(line.line_amount) is int

    @pytest.mark.parametrize("bad", [3.0, 2.5, True, "3"])
    def test_non_integer_amounts_are_rejected(self, bad):
        with pytest.raises(TypeError):
            price_line(ChargeItem.API_CALL, 100, 0, bad)

    def test_negative_values_are_rejected(self):
        with pytest.raises(ValueError):
            price_line(ChargeItem.API_CALL, -1, 0, 3)

    def test_discount_over_100_is_rejected(self):
        with pytest.raises(ValueError):
            price_invoice([], 101)

    def test_line_amount_is_frozen(self):
        line = price_line(ChargeItem.API_CALL, 1, 0, 1)
        with pytest.raises(AttributeError):
            line.line_amount = 999  # type: ignore[misc]
        assert isinstance(line, LineAmount)
