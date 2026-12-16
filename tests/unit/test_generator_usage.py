"""S3-b 원천 사용량 생성 — 설계서 STEP 2 ⑥, 5.2 규칙을 지키는지 확인한다."""

from datetime import timedelta
from itertools import pairwise

import pandas as pd
import pytest

from billing_check.billing.calculator import reprice_from_source
from billing_check.billing.rates import BillingPeriod, Rate, find_effective_rate
from billing_check.codes import ChargeItem, PlanId
from billing_check.generator import usage as usage_module
from billing_check.generator.master import contracts_active_in
from billing_check.generator.usage import (
    MAX_MONTHLY_CHANGE,
    USAGE_COLUMNS,
    UsageGenerationError,
    generate_usage,
    is_spike,
)


@pytest.fixture(scope="module")
def config(pipeline_data):
    return pipeline_data.config  # 공유 생성 결과 (tests/conftest.py, S4 결정 V6)


@pytest.fixture(scope="module")
def master(pipeline_data):
    return pipeline_data.master


@pytest.fixture(scope="module")
def result(pipeline_data):
    return pipeline_data.usage


@pytest.fixture(scope="module")
def rates(master):
    return [Rate.from_record(r) for r in master.plan_rates.to_dict("records")]


@pytest.fixture(scope="module")
def usage_wide(result, master):
    """계약·월별로 API와 STORAGE를 한 행에 펼친 표 + 요금제·할인율."""
    u = result.usage.assign(month=result.usage["usage_period_start"].map(lambda d: f"{d:%Y-%m}"))
    wide = u.pivot_table(index=["contract_id", "month"], columns="usage_type", values="quantity").reset_index()
    return wide.merge(master.contracts[["contract_id", "plan_id", "discount_pct"]], on="contract_id")


def included_qty(rates, plan, item, month):
    return find_effective_rate(rates, PlanId(plan), ChargeItem(item), BillingPeriod.of_month(month)).included_qty


class TestShape:
    def test_columns_and_count(self, result, config):
        assert list(result.usage.columns) == USAGE_COLUMNS
        assert len(result.usage) == config.expected.usage_records == 2500

    def test_ids_are_sequential(self, result):
        assert list(result.usage["usage_id"]) == [f"U{i:06d}" for i in range(1, 2501)]

    def test_one_row_per_contract_month_type(self, result):
        key = ["contract_id", "usage_type", "usage_period_start"]
        assert not result.usage.duplicated(key).any()

    def test_every_active_contract_month_has_both_items(self, result, master, config):
        # 설계서 T10: 사용 기간은 계약 기간 안. 유효한 달은 빠짐없이 2행
        u = result.usage
        for m in config.usage_months:
            start = BillingPeriod.of_month(m).start
            active = set(contracts_active_in(master.contracts, m)["contract_id"])
            in_month = u[u["usage_period_start"] == start]
            assert set(in_month["contract_id"]) == active, m
            assert (in_month.groupby("contract_id").size() == 2).all(), m

    def test_period_is_whole_month(self, result):
        for start, end in zip(result.usage["usage_period_start"], result.usage["usage_period_end"], strict=True):
            assert start.day == 1 and BillingPeriod.of_month(f"{start:%Y-%m}").end == end

    def test_collected_next_month_early_morning(self, result):
        for end, at in zip(result.usage["usage_period_end"], result.usage["collected_at"], strict=True):
            assert at.date() == end + timedelta(days=1) and at.hour == 2

    def test_quantities_are_non_negative_integers(self, result):
        q = result.usage["quantity"]
        assert pd.api.types.is_integer_dtype(q) and (q >= 0).all()


class TestMonthlyVariation:
    def test_month_over_month_change_within_20_percent(self, result):
        # 0인 달과 그다음 달은 경계 사례라 제외. 정수 변환(올림·반올림)으로 1단위 오차 허용
        u = result.usage.sort_values(["contract_id", "usage_type", "usage_period_start"])
        special = set(result.zero_usage_ids)
        for _, g in u.groupby(["contract_id", "usage_type"]):
            rows = list(g.itertuples())
            for prev, cur in pairwise(rows):
                if prev.usage_id in special or cur.usage_id in special or prev.quantity == 0:
                    continue
                if cur.usage_id in result.exact_included_ids or prev.usage_id in result.exact_included_ids:
                    continue
                assert abs(cur.quantity - prev.quantity) <= prev.quantity * MAX_MONTHLY_CHANGE + 1, (prev, cur)

    def test_some_contracts_use_less_than_included(self, usage_wide, rates):
        # 사용료 0원 사례가 실제로 있어야 경계값 테스트가 된다
        below = usage_wide.apply(
            lambda r: r[ChargeItem.API_CALL] <= included_qty(rates, r.plan_id, ChargeItem.API_CALL, r.month), axis=1
        )
        assert below.sum() >= 20


class TestEdgeCases:
    def test_zero_usage_months_about_one_percent(self, result):
        assert len(result.zero_usage_ids) == 13  # 1,250 × 1% = 12.5 → 13
        zero = result.usage[result.usage["usage_id"].isin(result.zero_usage_ids)]
        assert (zero["quantity"] == 0).all()
        assert (zero["usage_type"] == ChargeItem.API_CALL).all()

    def test_zero_usage_only_where_fee_was_already_zero(self, result, config, master, rates, monkeypatch):
        # 0으로 바꾸기 직전의 사용량을 붙잡아, 그 달이 원래 무료 범위(사용료 0원)였는지 본다
        original, before = usage_module._make_zero_usage_months, {}

        def spy(usage, *args, **kwargs):
            before.update(usage.set_index("usage_id")["quantity"])
            return original(usage, *args, **kwargs)

        monkeypatch.setattr(usage_module, "_make_zero_usage_months", spy)
        assert generate_usage(config, master).zero_usage_ids == result.zero_usage_ids
        plan = master.contracts.set_index("contract_id")["plan_id"]
        rows = result.usage[result.usage["usage_id"].isin(result.zero_usage_ids)]
        for r in rows.itertuples():
            month = f"{r.usage_period_start:%Y-%m}"
            assert before[r.usage_id] <= included_qty(rates, plan[r.contract_id], ChargeItem.API_CALL, month)

    def test_zero_usage_at_most_three_months_per_contract(self, result):
        rows = result.usage[result.usage["usage_id"].isin(result.zero_usage_ids)]
        assert rows.groupby("contract_id").size().max() <= 3

    def test_exact_included_qty_rows(self, result, master, rates):
        assert len(result.exact_included_ids) == 3
        assert not set(result.exact_included_ids) & set(result.zero_usage_ids)
        rows = result.usage[result.usage["usage_id"].isin(result.exact_included_ids)]
        plan = master.contracts.set_index("contract_id")["plan_id"]
        for r in rows.itertuples():
            month = f"{r.usage_period_start:%Y-%m}"
            assert r.quantity == included_qty(rates, plan[r.contract_id], r.usage_type, month)


class TestNoSpikeInNormalData:
    def test_no_normal_invoice_meets_r07_rule(self, usage_wide, rates):
        # 설계서 5.2·6.5: 정상 청구서는 R07 기준을 넘지 않아야 '정상 경고율 0%'가 성립한다
        for cid, g in usage_wide.sort_values("month").groupby("contract_id"):
            totals = [
                reprice_from_source(
                    PlanId(r.plan_id),
                    int(r.discount_pct),
                    {ChargeItem.API_CALL: int(r.API_CALL), ChargeItem.STORAGE: int(r.STORAGE)},
                    rates,
                    BillingPeriod.of_month(r.month),
                ).amount.total_amount
                for r in g.itertuples()
            ]
            for prev, cur in pairwise(totals):
                assert not is_spike(prev, cur), (cid, prev, cur)

    @pytest.mark.parametrize(
        ("prev", "cur", "expected"),
        [
            (100_000, 150_000, True),  # 정확히 150%, 정확히 +50,000 → 경고
            (100_000, 149_999, False),  # 150% 미만
            (60_000, 109_999, False),  # 183%지만 증가액 49,999원
            (209_000, 807_400, True),  # 설계서 4.8 예시
            (20_000, 60_000, False),  # 300%지만 소액(+40,000)
        ],
    )
    def test_is_spike_boundaries(self, prev, cur, expected):
        assert is_spike(prev, cur) is expected

    def test_contract_is_resampled_when_spike_drawn(self, config, master, monkeypatch):
        # 첫 번째 계약의 첫 추출만 일부러 급증으로 만들고, 다시 뽑는지 확인
        original = usage_module._draw_series
        calls = {"n": 0}

        def spiky_first(rng, plan, n_months):
            drawn = original(rng, plan, n_months)
            calls["n"] += 1
            if calls["n"] == 1:
                drawn[ChargeItem.API_CALL] = [v * (10 if i == n_months - 1 else 1) for i, v in enumerate(drawn[ChargeItem.API_CALL])]
            return drawn

        monkeypatch.setattr(usage_module, "_draw_series", spiky_first)
        res = generate_usage(config, master)
        assert res.resampled_contracts == {"CT00001": 1}

    def test_error_when_spike_cannot_be_avoided(self, config, master, monkeypatch):
        def always_spiky(rng, plan, n_months):
            return {ChargeItem.API_CALL: [10**4] + [10**7] * (n_months - 1), ChargeItem.STORAGE: [1] * n_months}

        monkeypatch.setattr(usage_module, "_draw_series", always_spiky)
        with pytest.raises(UsageGenerationError, match="R07"):
            generate_usage(config, master)


class TestReproducibility:
    def test_same_seed_same_usage(self, config, master, result):
        again = generate_usage(config, master)
        pd.testing.assert_frame_equal(again.usage, result.usage)
        assert again.zero_usage_ids == result.zero_usage_ids
        assert again.exact_included_ids == result.exact_included_ids
