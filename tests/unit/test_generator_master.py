"""S3-a 기준 정보 생성 — 설계서 STEP 2 ①~⑤, 5.1.1 규칙을 지키는지 확인한다."""

import dataclasses
from datetime import date

import pandas as pd
import pytest

from billing_check.billing.rates import BillingPeriod, Rate
from billing_check.codes import (
    ALLOWED_DISCOUNT_PCTS,
    ContractStatus,
    CustomerStatus,
    CustomerType,
    PlanId,
    StaffRole,
)
from billing_check.generator.master import (
    CONTRACT_COLUMNS,
    CUSTOMER_COLUMNS,
    build_master_data,
    contracts_active_in,
    first_of_next_month,
)


@pytest.fixture(scope="module")
def config(pipeline_data):
    return pipeline_data.config  # 공유 생성 결과 (tests/conftest.py, S4 결정 V6)


@pytest.fixture(scope="module")
def master(pipeline_data):
    return pipeline_data.master


def ids_in_group(master, group):
    return [cid for cid, g in master.customer_groups.items() if g == group]


def contracts_of(master, customer_ids):
    return master.contracts[master.contracts["customer_id"].isin(customer_ids)]


class TestFixedReferenceData:
    def test_rate_card_matches_design_document(self, master, rate_card):
        # 생성기의 요율표 = 설계서에서 옮긴 요율표(tests/fixtures) — 두 곳이 어긋나면 실패
        generated = [Rate.from_record(r) for r in master.plan_rates.to_dict("records")]
        assert generated == rate_card

    def test_plans_and_staff(self, master):
        assert list(master.plans["plan_id"]) == list(PlanId)
        assert list(master.staff["staff_id"]) == ["SYSTEM", "S01", "S02", "S03", "S04"]
        assert (master.staff["role"] == StaffRole.APPROVER).sum() == 1


class TestCustomers:
    def test_columns_and_count(self, master):
        assert list(master.customers.columns) == CUSTOMER_COLUMNS
        assert len(master.customers) == 100

    def test_ids_are_sequential_by_group(self, master):
        assert list(master.customers["customer_id"]) == [f"C{i:04d}" for i in range(1, 101)]
        groups = list(master.customer_groups.values())
        assert groups == ["G1"] * 67 + ["G2"] * 15 + ["G3"] * 8 + ["G4"] * 10

    def test_type_counts_are_exact(self, master):
        assert master.customers["customer_type"].value_counts().to_dict() == {
            CustomerType.SMB: 55, CustomerType.STARTUP: 30, CustomerType.ENTERPRISE: 15,
        }

    def test_g2_customers_are_enterprise_or_smb(self, master):
        g2 = master.customers[master.customers["customer_id"].isin(ids_in_group(master, "G2"))]
        assert set(g2["customer_type"]) <= {CustomerType.ENTERPRISE, CustomerType.SMB}

    def test_names_are_unique(self, master):
        names = master.customers["customer_name"]
        assert names.is_unique and names.str.len().min() > 0

    def test_signup_dates(self, master):
        c = master.customers.set_index("customer_id")["signup_date"]
        existing = ids_in_group(master, "G1") + ids_in_group(master, "G2") + ids_in_group(master, "G3")
        assert all(date(2024, 1, 1) <= c[i] <= date(2025, 9, 30) for i in existing)
        assert all(date(2025, 11, 1) <= c[i] <= date(2026, 8, 31) for i in ids_in_group(master, "G4"))

    def test_status_churned_only_g3(self, master):
        churned = master.customers.loc[master.customers["customer_status"] == CustomerStatus.CHURNED, "customer_id"]
        assert sorted(churned) == ids_in_group(master, "G3")


class TestContracts:
    def test_columns_and_count(self, master):
        assert list(master.contracts.columns) == CONTRACT_COLUMNS
        assert len(master.contracts) == 115
        assert list(master.contracts["contract_id"]) == [f"CT{i:05d}" for i in range(1, 116)]

    def test_contracts_per_customer(self, master):
        per = master.contracts["customer_id"].value_counts()
        assert sorted(per[per == 2].index) == ids_in_group(master, "G2")
        assert (per <= 2).all()

    def test_g2_second_contract_follows_first(self, master):
        for cid in ids_in_group(master, "G2"):
            ids = list(contracts_of(master, [cid])["contract_id"])
            assert int(ids[1][2:]) == int(ids[0][2:]) + 1

    def test_plan_counts_are_exact(self, master):
        assert master.contracts["plan_id"].value_counts().to_dict() == {
            PlanId.BASIC: 57, PlanId.STANDARD: 40, PlanId.PREMIUM: 18,
        }

    def test_enterprise_leans_to_higher_plans(self, master):
        # 요금제 배정은 무작위지만 대기업일수록 상위 요금제가 많아야 현실적이다
        rank = {PlanId.BASIC: 0, PlanId.STANDARD: 1, PlanId.PREMIUM: 2}
        c = master.contracts.merge(master.customers[["customer_id", "customer_type"]], on="customer_id")
        avg = c.assign(r=c["plan_id"].map(rank)).groupby("customer_type")["r"].mean()
        assert avg[CustomerType.ENTERPRISE] > avg[CustomerType.SMB] > avg[CustomerType.STARTUP]

    def test_discounts_are_allowed_values(self, master):
        assert set(master.contracts["discount_pct"]) <= set(ALLOWED_DISCOUNT_PCTS)
        assert 0.45 <= (master.contracts["discount_pct"] == 0).mean() <= 0.75  # 설계서: 약 60%

    def test_start_on_first_and_end_on_last_day(self, master):
        c = master.contracts
        assert (c["contract_start_date"].map(lambda d: d.day) == 1).all()
        ends = c["contract_end_date"].dropna()
        assert all(BillingPeriod.of_month(f"{d.year}-{d.month:02d}").end == d for d in ends)

    def test_first_contract_starts_month_after_signup(self, master):
        firsts = master.contracts.drop_duplicates("customer_id", keep="first")
        signup = master.customers.set_index("customer_id")["signup_date"]
        for r in firsts.itertuples():
            assert r.contract_start_date == first_of_next_month(signup[r.customer_id])

    def test_existing_contracts_start_before_period(self, master):
        not_new = contracts_of(master, ids_in_group(master, "G1") + ids_in_group(master, "G3"))
        assert (not_new["contract_start_date"] <= date(2025, 10, 1)).all()

    def test_g3_terminations_follow_config(self, master, config):
        ends = contracts_of(master, ids_in_group(master, "G3"))["contract_end_date"]
        by_month = ends.map(lambda d: f"{d.year}-{d.month:02d}").value_counts().to_dict()
        assert by_month == config.groups.g3_termination

    def test_g4_starts_follow_config(self, master, config):
        starts = contracts_of(master, ids_in_group(master, "G4"))["contract_start_date"]
        by_month = starts.map(lambda d: f"{d.year}-{d.month:02d}").value_counts().to_dict()
        assert by_month == config.groups.g4_start

    def test_g2_added_contracts_follow_config(self, master, config):
        seconds = contracts_of(master, ids_in_group(master, "G2")).groupby("customer_id").nth(1)
        in_period = seconds[seconds["contract_start_date"] >= date(2025, 11, 1)]
        by_month = in_period["contract_start_date"].map(lambda d: f"{d.year}-{d.month:02d}").value_counts().to_dict()
        assert by_month == config.groups.g2_second_added

    def test_only_g3_has_end_dates_and_status_matches(self, master, config):
        c = master.contracts
        has_end = c["contract_end_date"].notna()
        assert sorted(c.loc[has_end, "customer_id"]) == ids_in_group(master, "G3")
        terminated = c["contract_status"] == ContractStatus.TERMINATED
        assert (terminated == has_end).all()  # 해지 월이 모두 기준일 이전이므로
        assert all(d < config.as_of_date for d in c.loc[has_end, "contract_end_date"])


class TestLinkToInvoiceCounts:
    def test_active_contracts_per_month_match_design_table(self, master, config):
        # 설계서 5.1.1 ④: 계약 날짜만으로 센 월별 유효 계약 수 = 월별 청구서 기준값
        counts = {m: len(contracts_active_in(master.contracts, m)) for m in config.usage_months}
        assert counts == config.expected.monthly_invoices
        assert sum(counts.values()) == 1250

    def test_month_boundary_rules(self, master):
        # 7월 말일 해지 계약은 7월에는 유효, 8월에는 아님
        july_end = master.contracts[master.contracts["contract_end_date"] == date(2026, 7, 31)]
        assert len(july_end) == 1
        ids = set(july_end["contract_id"])
        assert ids <= set(contracts_active_in(master.contracts, "2026-07")["contract_id"])
        assert not ids & set(contracts_active_in(master.contracts, "2026-08")["contract_id"])


class TestReproducibility:
    def test_same_seed_same_data(self, config, master):
        again = build_master_data(config)
        pd.testing.assert_frame_equal(again.customers, master.customers)
        pd.testing.assert_frame_equal(again.contracts, master.contracts)

    def test_different_seed_different_data_same_rules(self, config, master):
        other = build_master_data(dataclasses.replace(config, master_seed=12345))
        assert not other.customers["customer_name"].equals(master.customers["customer_name"])
        # 시드가 달라도 그룹 규칙은 그대로 → 월별 유효 계약 수는 같다
        counts = {m: len(contracts_active_in(other.contracts, m)) for m in config.usage_months}
        assert counts == config.expected.monthly_invoices
        assert other.contracts["plan_id"].value_counts().to_dict() == master.contracts["plan_id"].value_counts().to_dict()
