"""S3-f 이의제기 15건 — review_log "S3-f 확정 계획"의 완료 기준 10가지."""

import re
from datetime import date, time, timedelta

import pandas as pd
import pytest

from billing_check.codes import (
    SYSTEM_STAFF_ID,
    DisputeChannel,
    DisputeStatus,
    DisputeType,
    EntityType,
    PaymentState,
    PaymentStatus,
    ScenarioCode,
    is_allowed_transition,
)
from billing_check.config import ConfigError, load_holidays
from billing_check.fingerprint import frame_fingerprint
from billing_check.generator.disputes import (
    CORRECTION_REQUIRED,
    DISPUTE_COLUMNS,
    EXPECTATION_COLUMNS,
    HISTORY_COLUMNS,
    NO_BILLING_ERROR,
    OVERPAYMENT_REFUND,
    business_days,
    generate_disputes,
)

APPROVED_HOLIDAYS = {  # 2026-11-30 사용자 승인 목록
    date(2026, 5, 1): "노동절",
    date(2026, 5, 5): "어린이날",
    date(2026, 5, 25): "부처님오신날 대체공휴일",
    date(2026, 6, 3): "전국동시지방선거일",
    date(2026, 8, 17): "광복절 대체공휴일",
    date(2026, 9, 24): "추석 연휴",
    date(2026, 9, 25): "추석",
    date(2026, 9, 26): "추석 연휴",
    date(2026, 10, 5): "개천절 대체공휴일",
    date(2026, 10, 9): "한글날",
}


@pytest.fixture(scope="module")
def stages(pipeline_data):
    d = pipeline_data  # 공유 생성 결과 (S4 결정 V6)
    return {"config": d.config, "master": d.master, "billing": d.billing, "payments": d.payments,
            "holidays": d.holidays, "result": d.disputes}


def upstream_fingerprints(stages) -> dict:
    names_b = ["usage_records", "invoices", "invoice_lines", "gt_invoice_labels", "gt_injections"]
    names_p = ["baseline_payments", "payments", "gt_invoice_labels", "gt_injections"]
    return {f"b.{n}": frame_fingerprint(getattr(stages["billing"], n)) for n in names_b} | {
        f"p.{n}": frame_fingerprint(getattr(stages["payments"], n)) for n in names_p
    }


@pytest.fixture(scope="module")
def result(stages):
    return stages["result"]


@pytest.fixture(scope="module")
def disputes(result):
    return result.disputes


@pytest.fixture(scope="module")
def expectations(result):
    return result.gt_dispute_expectations.set_index("dispute_id")


@pytest.fixture(scope="module")
def invoices(stages):
    return stages["billing"].invoices.set_index("invoice_id")


@pytest.fixture(scope="module")
def labels(result):
    return result.gt_invoice_labels.set_index("invoice_id")


# ---------------------------------------------------------------------------
# 공휴일 설정
# ---------------------------------------------------------------------------


class TestHolidays:
    def test_matches_approved_list(self, stages):
        assert stages["holidays"] == APPROVED_HOLIDAYS

    def test_business_days_exclude_weekends_and_holidays(self):
        days = business_days(date(2026, 9, 21), date(2026, 10, 11), APPROVED_HOLIDAYS)
        assert date(2026, 9, 24) not in days and date(2026, 9, 25) not in days  # 추석
        assert date(2026, 10, 5) not in days and date(2026, 10, 9) not in days  # 대체공휴일·한글날
        assert date(2026, 9, 26) not in days and date(2026, 10, 4) not in days  # 주말
        assert date(2026, 9, 23) in days and date(2026, 10, 6) in days

    @pytest.mark.parametrize(
        "text",
        [
            '[[holidays]]\ndate = 2026-05-01\nname = "노동절"\n[[holidays]]\ndate = 2026-05-01\nname = "중복"\n',  # 중복
            '[[holidays]]\ndate = 2025-05-01\nname = "노동절"\n',  # 연도 불일치
            '[[holidays]]\ndate = 2026-05-01\nname = ""\n',  # 빈 명칭
            "",  # 비어 있음
        ],
    )
    def test_invalid_holiday_files_rejected(self, tmp_path, text):
        f = tmp_path / "h.toml"
        f.write_text(text, encoding="utf-8")
        with pytest.raises(ConfigError):
            load_holidays(f)


# ---------------------------------------------------------------------------
# 1·2. 건수·배분·형식
# ---------------------------------------------------------------------------


class TestShapeAndAllocation:
    def test_columns(self, result):
        assert list(result.disputes.columns) == DISPUTE_COLUMNS
        assert list(result.status_history.columns) == HISTORY_COLUMNS
        assert list(result.gt_dispute_expectations.columns) == EXPECTATION_COLUMNS

    def test_fifteen_one_per_invoice(self, disputes, invoices):
        assert len(disputes) == 15
        assert disputes["invoice_id"].is_unique
        assert disputes["invoice_id"].isin(invoices.index).all()  # FK

    def test_allocation_matches_config(self, expectations, stages):
        counts = expectations["scenario_code"].value_counts().to_dict()
        expected = {s: n for s, n in stages["config"].dispute_counts.items() if n}
        assert counts == expected
        assert ScenarioCode.UNDER_BILLING not in counts and ScenarioCode.UNPAID not in counts

    def test_scenario_matches_invoice_label(self, expectations, labels):
        assert (expectations["scenario_code"] == expectations["invoice_id"].map(labels["scenario_code"])).all()

    def test_payment_dispute_only_on_double_payment(self, expectations, labels):
        pay = expectations[expectations["scenario_code"] == ScenarioCode.PAYMENT_MISMATCH]
        assert len(pay) == 1
        assert labels.at[pay["invoice_id"].iloc[0], "expected_payment_state"] == PaymentState.OVER

    def test_dispute_types_by_scenario(self, disputes, expectations):
        t = disputes.set_index("dispute_id")["dispute_type"]
        by = {s: sorted(t[expectations.index[expectations["scenario_code"] == s]]) for s in expectations["scenario_code"].unique()}
        assert by[ScenarioCode.RATE_ERROR] == [DisputeType.RATE_DOUBT] * 3
        assert by[ScenarioCode.USAGE_ERROR] == sorted([DisputeType.USAGE_DOUBT] * 2 + [DisputeType.AMOUNT_HIGH])
        assert by[ScenarioCode.DUPLICATE_CHARGE] == [DisputeType.DUPLICATE] * 2
        assert by[ScenarioCode.PAYMENT_MISMATCH] == [DisputeType.PAYMENT]
        assert by[ScenarioCode.GENUINE_SPIKE] == [DisputeType.AMOUNT_HIGH] * 3
        assert by[ScenarioCode.NORMAL] == sorted([DisputeType.AMOUNT_HIGH] * 2 + [DisputeType.OTHER])

    def test_initial_status_and_empty_fields(self, disputes):
        assert (disputes["dispute_status"] == DisputeStatus.RECEIVED).all()
        for col in ["assigned_staff_id", "resolved_at", "resolution_summary"]:
            assert disputes[col].isna().all(), col
        assert set(disputes["channel"]) <= set(DisputeChannel)

    def test_ids_ordered_by_received_at_then_invoice(self, disputes):
        assert list(disputes["dispute_id"]) == [f"DSP{i:05d}" for i in range(1, 16)]
        order = disputes.sort_values(["received_at", "invoice_id"], kind="stable")
        assert list(order["dispute_id"]) == list(disputes["dispute_id"])


# ---------------------------------------------------------------------------
# 3. 접수 일시 (KST)
# ---------------------------------------------------------------------------


class TestReceivedAt:
    def test_business_day_and_hours(self, disputes):
        for at in disputes["received_at"]:
            assert at.tzinfo is None  # 기존 데이터와 같은 형식: 시간대 표시 없음, KST
            assert at.isoweekday() <= 5, at
            assert at.date() not in APPROVED_HOLIDAYS, at
            assert time(9, 0) <= at.time() < time(18, 0), at

    def test_after_invoice_and_before_as_of(self, disputes, invoices, stages):
        last = stages["config"].as_of_date - timedelta(days=1)
        assert last == date(2026, 11, 19)
        for r in disputes.itertuples():
            assert invoices.at[r.invoice_id, "invoice_date"] < r.received_at.date() <= last

    def test_double_payment_dispute_after_second_payment(self, disputes, expectations, stages):
        iid = expectations.loc[expectations["scenario_code"] == ScenarioCode.PAYMENT_MISMATCH, "invoice_id"].iloc[0]
        p = stages["payments"].payments
        ok = p[(p["invoice_id"] == iid) & (p["payment_status"] == PaymentStatus.SUCCESS)]
        assert len(ok) == 2
        received = disputes.set_index("invoice_id").at[iid, "received_at"].date()
        assert received > ok["payment_date"].max()


# ---------------------------------------------------------------------------
# 4. 처리 이력
# ---------------------------------------------------------------------------


class TestStatusHistory:
    def test_one_receipt_row_per_dispute(self, result, stages):
        h, d = result.status_history, result.disputes
        assert list(h["history_id"]) == [f"H{i:07d}" for i in range(1, 16)]
        assert (h["entity_type"] == EntityType.DISPUTE).all()
        assert list(h["entity_id"]) == list(d["dispute_id"])  # T05 참조 유효 + 같은 순서
        assert (h["changed_at"].to_numpy() == d["received_at"].to_numpy()).all()
        assert (h["changed_by"] == SYSTEM_STAFF_ID).all()
        assert SYSTEM_STAFF_ID in set(stages["master"].staff["staff_id"])

    def test_transition_is_allowed(self, result):
        for r in result.status_history.itertuples():
            from_status = None if pd.isna(r.from_status) else r.from_status
            assert is_allowed_transition(EntityType.DISPUTE, from_status, r.to_status)


# ---------------------------------------------------------------------------
# 5. 정답 — 기대 결론, 정정 금액과 환불 금액 분리
# ---------------------------------------------------------------------------


class TestExpectations:
    def test_has_dispute(self, labels, disputes):
        assert labels["has_dispute"].notna().all()
        assert labels["has_dispute"].sum() == 15
        assert set(labels.index[labels["has_dispute"]]) == set(disputes["invoice_id"])

    def test_conclusion_counts(self, expectations):
        assert expectations["expected_conclusion"].value_counts().to_dict() == {
            CORRECTION_REQUIRED: 8, NO_BILLING_ERROR: 6, OVERPAYMENT_REFUND: 1,
        }

    def test_correction_amounts(self, expectations, labels):
        corr = expectations[expectations["expected_conclusion"] == CORRECTION_REQUIRED]
        lab = labels.loc[corr["invoice_id"]]
        # 정상 청구 금액 − 실제 청구 금액, 감액이면 음수
        assert (corr["expected_correction_amount"].to_numpy() == (lab["correct_total_amount"] - lab["billed_total_amount"]).to_numpy()).all()
        assert (corr["expected_correction_amount"] < 0).all()
        assert (corr["expected_refund_amount"] == 0).all()
        assert corr["expected_reason_code"].notna().all()

    def test_refund_amount_only_for_double_payment(self, expectations, labels):
        ref = expectations[expectations["expected_conclusion"] == OVERPAYMENT_REFUND].iloc[0]
        lab = labels.loc[ref["invoice_id"]]
        assert ref["expected_correction_amount"] == 0  # 청구 오류가 아니다
        assert ref["expected_refund_amount"] == lab["actual_paid_amount"] - lab["expected_paid_amount"] > 0
        assert pd.isna(ref["expected_reason_code"])

    def test_no_error_disputes_have_zero_amounts(self, expectations):
        ok = expectations[expectations["expected_conclusion"] == NO_BILLING_ERROR]
        assert len(ok) == 6
        assert (ok["expected_correction_amount"] == 0).all() and (ok["expected_refund_amount"] == 0).all()

    def test_amounts_never_mixed(self, expectations):
        both = (expectations["expected_correction_amount"] != 0) & (expectations["expected_refund_amount"] != 0)
        assert not both.any()


# ---------------------------------------------------------------------------
# 6. 고객 문장
# ---------------------------------------------------------------------------

GT_WORDS = ["주입", "정답", "시나리오", "ScenarioCode", "RATE_ERROR", "USAGE_ERROR", "DUPLICATE_CHARGE",
            "GENUINE_SPIKE", "PAYMENT_MISMATCH", "NORMAL", "R0", "INJ", "정상 금액", "correct"]


class TestCustomerRequest:
    def test_length(self, disputes):
        lengths = disputes["customer_request"].str.len()
        assert (lengths > 0).all() and (lengths <= 1000).all()

    @pytest.mark.parametrize("word", GT_WORDS)
    def test_contains_no_ground_truth(self, disputes, word):
        assert not disputes["customer_request"].str.contains(word, regex=False).any()

    def test_amounts_in_text_match_data(self, disputes, expectations, invoices, stages):
        lines = stages["billing"].invoice_lines
        for r in disputes.itertuples():
            text, inv = r.customer_request, invoices.loc[r.invoice_id]
            assert text.startswith(f"{inv['billing_period_start'].month}월분"), text
            numbers = {int(n.replace(",", "")) for n in re.findall(r"\d[\d,]*\d|\d", text)}
            scenario, dtype = expectations.at[r.dispute_id, "scenario_code"], r.dispute_type
            if dtype == DisputeType.RATE_DOUBT:
                api = lines[(lines["invoice_id"] == r.invoice_id) & (lines["charge_item"] == "API_CALL")]
                assert int(api["applied_unit_price"].iloc[0]) in numbers
            elif dtype == DisputeType.DUPLICATE:
                dup = lines[lines["invoice_id"] == r.invoice_id].groupby("charge_item").filter(lambda g: len(g) > 1)
                assert int(dup["line_amount"].iloc[0]) in numbers
            elif dtype == DisputeType.USAGE_DOUBT:
                billed = set(lines.loc[lines["invoice_id"] == r.invoice_id, "billed_qty"].astype(int))
                assert numbers & billed
            elif dtype == DisputeType.PAYMENT:
                assert int(inv["total_amount"]) in numbers
            elif dtype == DisputeType.OTHER:
                assert int(inv["base_fee_amount"]) in numbers
            else:  # AMOUNT_HIGH
                assert int(inv["total_amount"]) in numbers
            if scenario in (ScenarioCode.GENUINE_SPIKE, ScenarioCode.NORMAL) and dtype == DisputeType.AMOUNT_HIGH:
                prev = invoices[(invoices["contract_id"] == inv["contract_id"]) & (invoices["billing_period_start"] < inv["billing_period_start"])]
                assert int(prev.sort_values("billing_period_start")["total_amount"].iloc[-1]) in numbers

    def test_normal_amount_high_targets_noticeable_increase(self, disputes, expectations, invoices):
        normal = expectations[(expectations["scenario_code"] == ScenarioCode.NORMAL)]
        for did, row in normal.iterrows():
            if disputes.set_index("dispute_id").at[did, "dispute_type"] != DisputeType.AMOUNT_HIGH:
                continue
            inv = invoices.loc[row["invoice_id"]]
            prev = invoices[(invoices["contract_id"] == inv["contract_id"]) & (invoices["billing_period_start"] < inv["billing_period_start"])]
            before = int(prev.sort_values("billing_period_start")["total_amount"].iloc[-1])
            cur = int(inv["total_amount"])
            assert cur - before >= 10_000 and (cur - before) * 100 >= before * 10
            assert cur * 100 < before * 150 or cur - before < 50_000  # R07 기준 미만


# ---------------------------------------------------------------------------
# 7. 앞 단계 불변
# ---------------------------------------------------------------------------


class TestUpstreamUntouched:
    def test_billing_and_payment_outputs_unchanged(self, stages):
        # 이의제기 생성을 한 번 더 실행해, 실행 전후로 청구·결제 데이터가 그대로인지 본다
        before = upstream_fingerprints(stages)
        generate_disputes(stages["config"], stages["billing"], stages["payments"], stages["holidays"])
        assert upstream_fingerprints(stages) == before

    def test_labels_changed_only_in_has_dispute(self, labels, stages):
        before = stages["payments"].gt_invoice_labels.set_index("invoice_id")
        for col in before.columns:
            if col == "has_dispute":
                continue
            pd.testing.assert_series_equal(labels[col], before[col], check_names=False)


class TestReproducibility:
    def test_same_input_same_output(self, stages, result):
        again = generate_disputes(stages["config"], stages["billing"], stages["payments"], stages["holidays"])
        for name in ["disputes", "status_history", "gt_invoice_labels", "gt_dispute_expectations"]:
            assert frame_fingerprint(getattr(again, name)) == frame_fingerprint(getattr(result, name)), name
