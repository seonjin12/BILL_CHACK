"""S3-e 결제 생성 + 미결제(R05)·결제 불일치(R06).

1. 기준 결제: 고객은 받은 청구서 금액(오류 포함) 그대로 낸다. 기한이 지난 청구서는 모두 완납(T17)
2. 수납 시나리오: 미결제 16건(자동이체 실패만 10, 결제 없음 6), 결제 불일치 12건(부분 납부 6, 이중 결제 6)
3. T23 변경 추적: 기준 결제 + 기록 = 최종 결제, 되돌리면 기준, 기록 누락 없음 (행 삭제 포함)
4. 청구 데이터 불변: 수납 문제는 청구서를 고치지 않는다 (승인 조건 2)
5. 정답 라벨: 결제 칸, 기대 수납 상태, 시나리오
"""

from datetime import timedelta

import pandas as pd
import pytest

from billing_check.codes import PaymentMethod, PaymentState, PaymentStatus, RuleCode, ScenarioCode
from billing_check.fingerprint import frame_fingerprint
from billing_check.generator.changes import (
    CHANGE_COLUMNS,
    DELETE,
    INSERT,
    UPDATE,
    apply_changes,
    as_text_frame,
    diff_rows,
    revert_changes,
)
from billing_check.generator.payments import PAYMENT_COLUMNS, generate_payments


@pytest.fixture(scope="module")
def stages(pipeline_data):
    d = pipeline_data  # 공유 생성 결과 (S4 결정 V6)
    return {"config": d.config, "master": d.master, "billing": d.billing, "result": d.payments}


BILLING_TABLES = ["usage_records", "invoices", "invoice_lines", "gt_invoice_labels", "gt_injections"]


@pytest.fixture(scope="module")
def config(stages):
    return stages["config"]


@pytest.fixture(scope="module")
def result(stages):
    return stages["result"]


@pytest.fixture(scope="module")
def invoices(stages):
    return stages["billing"].invoices.set_index("invoice_id")


@pytest.fixture(scope="module")
def labels(result):
    return result.gt_invoice_labels.set_index("invoice_id")


def success_sum(payments: pd.DataFrame) -> pd.Series:
    return payments[payments["payment_status"] == PaymentStatus.SUCCESS].groupby("invoice_id")["payment_amount"].sum()


def ids_of(labels, scenario):
    return list(labels.index[labels["scenario_code"] == scenario])


# ---------------------------------------------------------------------------
# 1. 기준 결제
# ---------------------------------------------------------------------------


class TestBaselinePayments:
    def test_columns_and_ids(self, result):
        p = result.baseline_payments
        assert list(p.columns) == PAYMENT_COLUMNS
        assert list(p["payment_id"]) == [f"PAY{i:07d}" for i in range(1, len(p) + 1)]

    def test_overdue_invoices_are_fully_paid(self, result, invoices, config):
        # T17: 기한이 지난 청구서는 성공 결제 합계 = 청구액 (청구 오류가 있어도 청구된 금액대로 냄)
        paid = success_sum(result.baseline_payments)
        overdue = invoices[invoices["due_date"] < config.as_of_date]
        assert (overdue.index.map(paid).fillna(0) == overdue["total_amount"]).all()

    def test_not_yet_due_month_is_paid_in_full_or_pending(self, result, invoices, config):
        pending = invoices[invoices["due_date"] >= config.as_of_date]
        assert set(pending["billing_period_start"].map(lambda d: f"{d:%Y-%m}")) == {"2026-10"}
        paid = success_sum(result.baseline_payments).reindex(pending.index).fillna(0)
        assert ((paid == 0) | (paid == pending["total_amount"])).all()
        share = (paid > 0).mean()
        assert 0.50 <= share <= 0.70  # 설계서: 약 60%

    def test_dates_within_invoice_date_and_as_of(self, result, invoices, config):
        p = result.baseline_payments
        issued = p["invoice_id"].map(invoices["invoice_date"])
        assert (p["payment_date"] >= issued).all()
        assert (p["payment_date"] <= config.as_of_date).all()

    def test_failed_payments_are_auto_debit_on_due_date_then_retried(self, result, invoices):
        p = result.baseline_payments
        failed = p[p["payment_status"] == PaymentStatus.FAILED]
        assert len(failed) >= 1
        assert (failed["payment_method"] == PaymentMethod.AUTO_DEBIT).all()
        assert (failed["payment_date"] == failed["invoice_id"].map(invoices["due_date"])).all()
        for r in failed.itertuples():
            retry = p[(p["invoice_id"] == r.invoice_id) & (p["payment_status"] == PaymentStatus.SUCCESS)]
            assert len(retry) == 1 and retry["payment_date"].iloc[0] > r.payment_date

    def test_realistic_mix(self, result, invoices):
        p = result.baseline_payments
        success = p[p["payment_status"] == PaymentStatus.SUCCESS]
        per_invoice = success.groupby("invoice_id").size()
        assert (per_invoice == 2).sum() >= 1  # 분할 납부가 있다
        late = success[success["payment_date"] > success["invoice_id"].map(invoices["due_date"])]
        assert len(late) >= 1  # 연체 후 완납이 있다 (오류 아님)
        assert set(p["payment_method"]) == set(PaymentMethod)

    def test_one_method_per_contract(self, result, invoices):
        p = result.baseline_payments.assign(contract_id=lambda d: d["invoice_id"].map(invoices["contract_id"]))
        assert (p.groupby("contract_id")["payment_method"].nunique() == 1).all()


# ---------------------------------------------------------------------------
# 2. 수납 시나리오
# ---------------------------------------------------------------------------


class TestScenarios:
    def test_counts_and_one_scenario_per_invoice(self, labels, stages):
        counts = labels["scenario_code"].value_counts()
        assert counts[ScenarioCode.UNPAID] == 16 and counts[ScenarioCode.PAYMENT_MISMATCH] == 12
        assert counts[ScenarioCode.NORMAL] == 1250 - 50 - 28
        before = stages["billing"].gt_invoice_labels.set_index("invoice_id")["scenario_code"]
        payment_ids = ids_of(labels, ScenarioCode.UNPAID) + ids_of(labels, ScenarioCode.PAYMENT_MISMATCH)
        assert (before[payment_ids] == ScenarioCode.NORMAL).all()  # 청구 시나리오 청구서와 겹치지 않음

    def test_unpaid(self, result, labels, invoices, config):
        p = result.payments
        auto_failed, no_record = 0, 0
        for iid in ids_of(labels, ScenarioCode.UNPAID):
            assert invoices.at[iid, "due_date"] < config.as_of_date
            rows = p[p["invoice_id"] == iid]
            assert (rows["payment_status"] != PaymentStatus.SUCCESS).all()
            if rows.empty:
                no_record += 1
            else:
                assert (rows["payment_status"] == PaymentStatus.FAILED).all()
                assert (rows["payment_method"] == PaymentMethod.AUTO_DEBIT).all()
                auto_failed += 1
        assert (auto_failed, no_record) == (10, 6)

    def test_partial_payment_is_half_floored_to_thousand(self, result, labels, invoices):
        short = labels[labels["expected_payment_state"] == PaymentState.SHORT]
        assert len(short) == 6
        paid = success_sum(result.payments)
        for iid in short.index:
            total = invoices.at[iid, "total_amount"]
            assert paid[iid] == int(total * 0.5) // 1000 * 1000

    def test_double_payment_next_day_other_method(self, result, labels):
        over = labels[labels["expected_payment_state"] == PaymentState.OVER]
        assert len(over) == 6
        for iid in over.index:
            rows = result.payments[(result.payments["invoice_id"] == iid) & (result.payments["payment_status"] == PaymentStatus.SUCCESS)].sort_values("payment_date")
            assert len(rows) == 2
            assert rows["payment_amount"].nunique() == 1
            assert rows["payment_method"].nunique() == 2
            assert rows["payment_date"].iloc[1] == rows["payment_date"].iloc[0] + timedelta(days=1)

    def test_examples_by_hand(self, labels):
        # 부분 납부: 216,700 × 0.5 = 108,350 → 천 원 단위 버림 108,000 → 차액 −108,700
        assert labels.loc["INV-202512-00079", ["actual_paid_amount", "payment_error_amount"]].tolist() == [108_000, -108_700]
        # 이중 결제: 118,928 × 2 = 237,856 → 초과 118,928
        assert labels.loc["INV-202608-00037", ["actual_paid_amount", "payment_error_amount"]].tolist() == [237_856, 118_928]
        # 미결제: 902,964원 전액 미수
        assert labels.loc["INV-202609-00100", ["actual_paid_amount", "payment_error_amount"]].tolist() == [0, -902_964]


# ---------------------------------------------------------------------------
# 3. T23 변경 추적 (행 삭제 포함)
# ---------------------------------------------------------------------------


class TestT23Payments:
    def test_rebuild(self, result):
        rebuilt = apply_changes(result.baseline_payments, "payment_id", "payments", result.gt_injections)
        pd.testing.assert_frame_equal(rebuilt, as_text_frame(result.payments))

    def test_restore(self, result):
        restored = revert_changes(result.payments, "payment_id", "payments", result.gt_injections)
        pd.testing.assert_frame_equal(restored, as_text_frame(result.baseline_payments))

    def test_every_difference_is_logged(self, result):
        changed, inserted, deleted = diff_rows(result.baseline_payments, result.payments, "payment_id")
        log = result.gt_injections
        assert changed == {(r.target_id, r.target_column) for r in log[log["change_type"] == UPDATE].itertuples()}
        assert inserted == set(log.loc[log["change_type"] == INSERT, "target_id"])
        assert deleted == set(log.loc[log["change_type"] == DELETE, "target_id"])
        assert deleted  # 행 삭제가 실제로 있었다

    def test_log_continues_billing_log(self, result, stages):
        log, prev = result.gt_injections, stages["billing"].gt_injections
        assert list(log.columns) == CHANGE_COLUMNS
        assert list(log["change_seq"]) == list(range(len(prev) + 1, len(prev) + len(log) + 1))
        assert sorted(log["injection_id"].unique()) == [f"INJ{i:03d}" for i in range(51, 79)]
        assert (log["target_table"] == "payments").all()


# ---------------------------------------------------------------------------
# 4. 청구 데이터·앞 단계 불변
# ---------------------------------------------------------------------------


class TestBillingUntouched:
    def test_billing_outputs_unchanged(self, stages):
        # 결제 생성을 한 번 더 실행해, 실행 전후로 청구 데이터가 그대로인지 본다
        before = {n: frame_fingerprint(getattr(stages["billing"], n)) for n in BILLING_TABLES}
        generate_payments(stages["config"], stages["master"], stages["billing"])
        assert {n: frame_fingerprint(getattr(stages["billing"], n)) for n in BILLING_TABLES} == before

    def test_billing_error_labels_kept(self, labels, stages):
        before = stages["billing"].gt_invoice_labels.set_index("invoice_id")
        for col in ["is_billing_error", "correct_total_amount", "billed_total_amount", "billing_error_amount", "calculation_basis"]:
            pd.testing.assert_series_equal(labels[col], before[col], check_names=False)
        assert labels["is_billing_error"].sum() == 40


# ---------------------------------------------------------------------------
# 5. 정답 라벨 결제 칸
# ---------------------------------------------------------------------------


class TestPaymentLabels:
    def test_fields_filled(self, labels):
        for col in ["is_payment_error", "expected_paid_amount", "actual_paid_amount", "payment_error_amount", "expected_payment_state"]:
            assert labels[col].notna().all(), col
        assert labels["has_dispute"].isna().all()  # 이의제기는 S3-f

    def test_amounts(self, labels, invoices, result):
        assert (labels["expected_paid_amount"] == invoices["total_amount"].reindex(labels.index)).all()
        assert (labels["actual_paid_amount"] == success_sum(result.payments).reindex(labels.index).fillna(0)).all()

    def test_expected_state_matches_data(self, labels, invoices, config):
        # 시나리오로 정한 기대 상태가, 데이터를 설계서 3.7 판정표로 읽은 결과와 같다
        for iid, r in labels.iterrows():
            total, paid, due = invoices.at[iid, "total_amount"], r["actual_paid_amount"], invoices.at[iid, "due_date"]
            if paid == total:
                state = PaymentState.PAID
            elif paid > total:
                state = PaymentState.OVER
            elif due < config.as_of_date:
                state = PaymentState.UNPAID if paid == 0 else PaymentState.SHORT
            else:
                state = PaymentState.PENDING
            assert r["expected_payment_state"] == state, iid

    def test_payment_error_flags(self, labels):
        err = labels[labels["is_payment_error"] == True]
        assert set(err["scenario_code"]) == {ScenarioCode.UNPAID, ScenarioCode.PAYMENT_MISMATCH}
        assert len(err) == 28
        ok = labels[labels["is_payment_error"] == False]
        assert (ok["payment_error_amount"] == 0).all()  # 기한 전 납부 대기도 오류 금액 0
        assert (labels.loc[ids_of(labels, ScenarioCode.UNPAID), "payment_error_amount"] < 0).all()

    def test_expected_rules(self, labels):
        assert (labels.loc[ids_of(labels, ScenarioCode.UNPAID), "expected_rule"] == RuleCode.R05).all()
        assert (labels.loc[ids_of(labels, ScenarioCode.PAYMENT_MISMATCH), "expected_rule"] == RuleCode.R06).all()

    def test_pending_count(self, labels):
        assert (labels["expected_payment_state"] == PaymentState.PENDING).sum() == 46


class TestReproducibility:
    def test_same_input_same_output(self, stages, result):
        again = generate_payments(stages["config"], stages["master"], stages["billing"])
        for name in ["baseline_payments", "payments", "gt_invoice_labels", "gt_injections"]:
            assert frame_fingerprint(getattr(again, name)) == frame_fingerprint(getattr(result, name)), name


# ---------------------------------------------------------------------------
# 6. 계약의 기본 결제 수단과 개별 결제 거래의 결제 수단 (S3-e 검토 의견 1)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def contract_method(result, invoices):
    """기준 결제(시나리오 주입 전)에서 계약마다 쓰인 결제 수단 = 계약의 기본 결제 수단."""
    p = result.baseline_payments.assign(contract_id=lambda d: d["invoice_id"].map(invoices["contract_id"]))
    per = p.groupby("contract_id")["payment_method"].unique()
    assert (per.map(len) == 1).all()
    return per.map(lambda m: m[0])


class TestPaymentMethodPolicy:
    """계약의 기본 결제 수단은 고정하고, 이중 결제 시나리오의 '추가 거래'에만 다른 수단을 허용한다."""

    def test_contract_table_has_no_payment_method_column(self, stages):
        # 결제 수단은 계약 테이블에 저장하지 않는다 → 시나리오가 계약 정보를 바꿀 수 없다
        assert "payment_method" not in stages["master"].contracts.columns

    def test_only_inserted_double_payment_rows_use_another_method(self, result, invoices, contract_method):
        final = result.payments.assign(contract_id=lambda d: d["invoice_id"].map(invoices["contract_id"]))
        expected = final["contract_id"].map(contract_method)
        other = final[final["payment_method"] != expected]
        log = result.gt_injections
        inserted = set(log.loc[(log["change_type"] == INSERT) & (log["scenario_code"] == ScenarioCode.PAYMENT_MISMATCH), "target_id"])
        assert set(other["payment_id"]) == inserted  # 다른 수단 = 이중 결제로 추가된 거래 6건뿐
        assert len(inserted) == 6

    def test_double_payment_first_transaction_uses_contract_method(self, result, labels, invoices, contract_method):
        log = result.gt_injections
        inserted = set(log.loc[log["change_type"] == INSERT, "target_id"])
        for iid in labels.index[labels["expected_payment_state"] == PaymentState.OVER]:
            rows = result.payments[result.payments["invoice_id"] == iid]
            original = rows[~rows["payment_id"].isin(inserted)]
            extra = rows[rows["payment_id"].isin(inserted)]
            cm = contract_method[invoices.at[iid, "contract_id"]]
            assert (original["payment_method"] == cm).all()
            assert (extra["payment_method"] != cm).all()

    def test_scenarios_never_change_payment_method_of_existing_rows(self, result):
        log = result.gt_injections
        assert not (log["target_column"] == "payment_method").any()

    def test_normal_payments_untouched_by_scenarios(self, result, labels):
        # 수납 시나리오가 없는 청구서의 결제 행은 기준 결제와 완전히 같다
        scenario_ids = set(labels.index[labels["scenario_code"].isin([ScenarioCode.UNPAID, ScenarioCode.PAYMENT_MISMATCH])])
        base = result.baseline_payments[~result.baseline_payments["invoice_id"].isin(scenario_ids)].reset_index(drop=True)
        final = result.payments[~result.payments["invoice_id"].isin(scenario_ids)].reset_index(drop=True)
        pd.testing.assert_frame_equal(as_text_frame(base), as_text_frame(final))
