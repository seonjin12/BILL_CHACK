"""유효 요율 찾기와 청구 기간 (설계서 3.6)."""

from dataclasses import replace
from datetime import date

import pytest

from billing_check.billing.rates import BillingPeriod, RateLookupError, find_effective_rate
from billing_check.codes import ChargeItem, PlanId


class TestBillingPeriod:
    def test_month_has_first_and_last_day(self):
        p = BillingPeriod.of_month("2026-09")
        assert (p.start, p.end) == (date(2026, 9, 1), date(2026, 9, 30))
        assert p.usage_month == "2026-09"

    def test_31_day_month_and_february(self):
        assert BillingPeriod.of_month("2026-10").end == date(2026, 10, 31)
        assert BillingPeriod.of_month("2028-02").end == date(2028, 2, 29)  # 윤년


class TestFindEffectiveRate:
    def test_standard_api_rate_changes_on_august_first(self, rate_card):
        # 설계서 3.6 예시: 2026-07 → R005(4원), 2026-08 → R006(3원)
        july = find_effective_rate(rate_card, PlanId.STANDARD, ChargeItem.API_CALL, BillingPeriod.of_month("2026-07"))
        august = find_effective_rate(rate_card, PlanId.STANDARD, ChargeItem.API_CALL, BillingPeriod.of_month("2026-08"))
        assert (july.rate_id, july.unit_price) == ("R005", 4)
        assert (august.rate_id, august.unit_price) == ("R006", 3)

    @pytest.mark.parametrize("month", ["2026-05", "2026-06", "2026-07", "2026-08", "2026-09", "2026-10"])
    def test_every_plan_item_has_exactly_one_rate_each_month(self, rate_card, month):
        # 데이터 기간 6개월 동안 요율 빈틈·중복이 없다 (설계서 T11)
        period = BillingPeriod.of_month(month)
        for plan in PlanId:
            for item in ChargeItem:
                find_effective_rate(rate_card, plan, item, period)  # 오류가 나지 않으면 통과

    def test_no_rate_raises(self, rate_card):
        before_all_rates = BillingPeriod.of_month("2023-12")
        with pytest.raises(RateLookupError, match="없음"):
            find_effective_rate(rate_card, PlanId.BASIC, ChargeItem.API_CALL, before_all_rates)

    def test_overlapping_rates_raise(self, rate_card):
        # R005의 종료일을 지우면 2026-08에 R005와 R006이 겹친다
        broken = [replace(r, effective_to=None) if r.rate_id == "R005" else r for r in rate_card]
        with pytest.raises(RateLookupError, match="R005, R006"):
            find_effective_rate(broken, PlanId.STANDARD, ChargeItem.API_CALL, BillingPeriod.of_month("2026-08"))

    def test_rate_must_cover_whole_period(self, rate_card):
        # 월 중간에 시작하는 요율은 그 달 전체를 덮지 못하므로 적용하지 않는다(일할 계산 없음)
        r = next(r for r in rate_card if r.rate_id == "R006")
        mid_month = replace(r, effective_from=date(2026, 8, 15))
        assert not mid_month.covers(BillingPeriod.of_month("2026-08"))
        assert mid_month.covers(BillingPeriod.of_month("2026-09"))
