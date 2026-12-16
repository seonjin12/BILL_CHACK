"""S6 정산·대사 엔진 테스트 — 설계서 3.7 판정표, 경계값, 실제 데이터."""

import ast
from datetime import date, timedelta

import pandas as pd
import pytest

from billing_check.codes import PaymentState
from billing_check.config import PROJECT_ROOT
from billing_check.reconciliation.payment_status import (
    RESULT_COLUMNS,
    ReconciliationInputError,
    judge,
    reconcile,
    state_counts,
)
from billing_check.validation.loading import load_app_data

AS_OF = date(2026, 11, 20)
DUE_PASSED = date(2026, 10, 25)
DUE_AHEAD = date(2026, 11, 25)


def invoices(*rows):
    """rows: (invoice_id, due_date, total_amount)"""
    df = pd.DataFrame(rows, columns=["invoice_id", "due_date", "total_amount"])
    df["total_amount"] = pd.array(list(df["total_amount"]), dtype="Int64")
    return df


def payments(*rows):
    """rows: (invoice_id, payment_date, amount, status)"""
    df = pd.DataFrame(rows, columns=["invoice_id", "payment_date", "payment_amount", "payment_status"])
    df["payment_amount"] = pd.array(list(df["payment_amount"]), dtype="Int64")
    return df


NO_PAYMENTS = payments()


def one(inv, pay, as_of=AS_OF) -> dict:
    result = reconcile(inv, pay, as_of)
    assert len(result) == 1
    return result.iloc[0].to_dict()


# ---------------------------------------------------------------- 상태 5종 (손 예시)


class TestFiveStates:
    def test_paid(self):
        r = one(invoices(("A", DUE_PASSED, 110_000)), payments(("A", date(2026, 10, 20), 110_000, "SUCCESS")))
        assert (r["payment_state"], r["paid_amount"], r["difference"]) == ("PAID", 110_000, 0)
        assert pd.isna(r["days_overdue"])  # 연체일수는 UNPAID·SHORT에만

    def test_pending(self):
        r = one(invoices(("A", DUE_AHEAD, 110_000)), NO_PAYMENTS)
        assert (r["payment_state"], r["paid_amount"], r["difference"]) == ("PENDING", 0, -110_000)

    def test_unpaid(self):
        r = one(invoices(("A", DUE_PASSED, 110_000)), NO_PAYMENTS)
        assert (r["payment_state"], r["difference"], r["days_overdue"]) == ("UNPAID", -110_000, 26)

    def test_short(self):
        r = one(invoices(("A", DUE_PASSED, 110_000)), payments(("A", date(2026, 10, 20), 100_000, "SUCCESS")))
        assert (r["payment_state"], r["difference"], r["days_overdue"]) == ("SHORT", -10_000, 26)

    def test_over(self):
        r = one(invoices(("A", DUE_PASSED, 110_000)), payments(("A", date(2026, 10, 20), 110_000, "SUCCESS"),
                                                                ("A", date(2026, 10, 21), 110_000, "SUCCESS")))
        assert (r["payment_state"], r["paid_amount"], r["difference"], r["success_count"]) == ("OVER", 220_000, 110_000, 2)


# ---------------------------------------------------------------- 경계값


class TestBoundaries:
    def test_due_equal_to_as_of_is_still_pending(self):
        assert one(invoices(("A", AS_OF, 1000)), NO_PAYMENTS)["payment_state"] == "PENDING"

    def test_one_day_after_due_is_unpaid(self):
        r = one(invoices(("A", AS_OF - timedelta(days=1), 1000)), NO_PAYMENTS)
        assert (r["payment_state"], r["days_overdue"]) == ("UNPAID", 1)

    def test_split_payments_summing_to_total_are_paid(self):
        pay = payments(("A", date(2026, 10, 1), 40_000, "SUCCESS"), ("A", date(2026, 10, 10), 30_000, "SUCCESS"),
                       ("A", date(2026, 10, 20), 40_000, "SUCCESS"))
        r = one(invoices(("A", DUE_PASSED, 110_000)), pay)
        assert (r["payment_state"], r["success_count"]) == ("PAID", 3)

    def test_retry_after_failure_is_paid(self):
        pay = payments(("A", date(2026, 10, 20), 110_000, "FAILED"), ("A", date(2026, 10, 22), 110_000, "SUCCESS"))
        r = one(invoices(("A", DUE_PASSED, 110_000)), pay)
        assert (r["payment_state"], r["paid_amount"], r["success_count"], r["failed_count"]) == ("PAID", 110_000, 1, 1)

    @pytest.mark.parametrize("status", ["FAILED", "CANCELLED"])
    def test_failed_or_cancelled_amount_is_not_added(self, status):
        pay = payments(("A", date(2026, 10, 20), 110_000, status))
        assert one(invoices(("A", DUE_PASSED, 110_000)), pay)["payment_state"] == "UNPAID"
        assert one(invoices(("A", DUE_AHEAD, 110_000)), pay)["payment_state"] == "PENDING"

    def test_partial_payment_before_due_is_pending(self):
        pay = payments(("A", date(2026, 11, 10), 50_000, "SUCCESS"))
        r = one(invoices(("A", DUE_AHEAD, 110_000)), pay)
        assert r["payment_state"] == "PENDING"
        assert pd.isna(r["days_overdue"])

    def test_over_payment_before_due_is_over(self):
        pay = payments(("A", date(2026, 11, 10), 110_001, "SUCCESS"))
        assert one(invoices(("A", DUE_AHEAD, 110_000)), pay)["payment_state"] == "OVER"

    def test_one_won_short_is_short(self):  # 허용 오차 0원
        pay = payments(("A", date(2026, 10, 20), 109_999, "SUCCESS"))
        assert one(invoices(("A", DUE_PASSED, 110_000)), pay)["payment_state"] == "SHORT"

    def test_payment_on_as_of_counts_after_does_not(self):
        on = payments(("A", AS_OF, 1000, "SUCCESS"))
        after = payments(("A", AS_OF + timedelta(days=1), 1000, "SUCCESS"))
        assert one(invoices(("A", DUE_PASSED, 1000)), on)["payment_state"] == "PAID"
        r = one(invoices(("A", DUE_PASSED, 1000)), after)
        assert (r["payment_state"], r["paid_amount"], r["success_count"]) == ("UNPAID", 0, 0)

    def test_late_payment_is_paid(self):  # 결정 C5: 기한 후 납부도 PAID
        pay = payments(("A", DUE_PASSED + timedelta(days=10), 1000, "SUCCESS"))
        assert one(invoices(("A", DUE_PASSED, 1000)), pay)["payment_state"] == "PAID"

    def test_same_as_of_changes_state_over_time(self):
        inv, pay = invoices(("A", DUE_AHEAD, 1000)), NO_PAYMENTS
        assert one(inv, pay, DUE_AHEAD)["payment_state"] == "PENDING"
        assert one(inv, pay, DUE_AHEAD + timedelta(days=1))["payment_state"] == "UNPAID"


class TestJudgeTable:
    """judge()가 판정표의 모든 칸을 덮는지 (청구 1,000원)."""

    @pytest.mark.parametrize(("paid", "due", "expected"), [
        (1000, DUE_PASSED, "PAID"), (1000, DUE_AHEAD, "PAID"),
        (1001, DUE_PASSED, "OVER"), (1001, DUE_AHEAD, "OVER"),
        (0, DUE_AHEAD, "PENDING"), (999, DUE_AHEAD, "PENDING"), (0, AS_OF, "PENDING"),
        (0, DUE_PASSED, "UNPAID"), (1, DUE_PASSED, "SHORT"), (999, DUE_PASSED, "SHORT"),
    ])
    def test_cell(self, paid, due, expected):
        assert judge(1000, paid, due, AS_OF) == PaymentState(expected)


# ---------------------------------------------------------------- 입력·출력 형태


class TestShape:
    def test_columns_types_and_order(self):
        inv = invoices(("B", DUE_PASSED, 1000), ("A", DUE_AHEAD, 2000))
        result = reconcile(inv, payments(("B", date(2026, 10, 1), 1000, "SUCCESS")), AS_OF)
        assert list(result.columns) == RESULT_COLUMNS
        assert list(result["invoice_id"]) == ["A", "B"]
        for col in ["billed_amount", "paid_amount", "difference", "success_count", "failed_count", "days_overdue"]:
            assert str(result[col].dtype) == "Int64", col
        assert all(isinstance(d, date) for d in result["due_date"])

    def test_large_amounts_stay_exact(self):
        big = 9_007_199_254_740_993  # float로 바꾸면 값이 달라지는 정수
        pay = payments(("A", date(2026, 10, 1), big - 1, "SUCCESS"), ("A", date(2026, 10, 2), 1, "SUCCESS"))
        r = one(invoices(("A", DUE_PASSED, big)), pay)
        assert (r["payment_state"], r["paid_amount"]) == ("PAID", big)

    def test_input_not_modified_and_deterministic(self):
        inv = invoices(("A", DUE_PASSED, 1000), ("B", DUE_AHEAD, 500))
        pay = payments(("A", date(2026, 10, 1), 1000, "SUCCESS"))
        before = (inv.copy(), pay.copy())
        first = reconcile(inv, pay, AS_OF)
        pd.testing.assert_frame_equal(inv, before[0])
        pd.testing.assert_frame_equal(pay, before[1])
        pd.testing.assert_frame_equal(first, reconcile(inv, pay.iloc[::-1], AS_OF))  # 결제 순서와 무관

    def test_accepts_text_dates(self):
        inv = invoices(("A", "2026-10-25", 1000))
        pay = payments(("A", "2026-10-20", 1000, "SUCCESS"))
        assert one(inv, pay)["payment_state"] == "PAID"

    def test_state_counts_include_zero(self):
        result = reconcile(invoices(("A", DUE_PASSED, 1000)), NO_PAYMENTS, AS_OF)
        assert state_counts(result) == {"PAID": 0, "PENDING": 0, "UNPAID": 1, "SHORT": 0, "OVER": 0}


class TestBadInput:
    def test_payment_for_unknown_invoice_stops(self):  # 결정 C6: 조용히 버리지 않는다
        with pytest.raises(ReconciliationInputError, match="없는 청구서"):
            reconcile(invoices(("A", DUE_PASSED, 1000)), payments(("Z", date(2026, 10, 1), 1000, "SUCCESS")), AS_OF)

    def test_unknown_payment_status_stops(self):
        with pytest.raises(ReconciliationInputError, match="결제 상태"):
            reconcile(invoices(("A", DUE_PASSED, 1000)), payments(("A", date(2026, 10, 1), 1000, "REFUNDED")), AS_OF)

    def test_duplicate_invoice_id_stops(self):
        with pytest.raises(ReconciliationInputError, match="중복"):
            reconcile(invoices(("A", DUE_PASSED, 1000), ("A", DUE_PASSED, 1000)), NO_PAYMENTS, AS_OF)

    def test_missing_amount_stops(self):
        inv = invoices(("A", DUE_PASSED, 1000))
        inv["total_amount"] = pd.array([None], dtype="Int64")
        with pytest.raises(ReconciliationInputError, match="정수"):
            reconcile(inv, NO_PAYMENTS, AS_OF)


# ---------------------------------------------------------------- 원칙 (C1·원칙 ②)


def test_module_reads_only_invoices_and_payments():
    path = PROJECT_ROOT / "src" / "billing_check" / "reconciliation" / "payment_status.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imported = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | {
        a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert imported <= {"__future__", "collections", "datetime", "pandas", "billing_check.codes"}
    text = path.read_text(encoding="utf-8").split('"""', 2)[2]  # 모듈 설명 이후 코드
    for name in ["invoice_lines", "usage_records", "corrections", "detection_results", "ground_truth", "gt_"]:
        assert name not in text, name


# ---------------------------------------------------------------- 실제 데이터 (완료 기준 4·5)


@pytest.fixture(scope="module")
def real(saved_output, pipeline_data):
    app = load_app_data(saved_output / "app_data").tables
    return reconcile(app["invoices"], app["payments"], pipeline_data.config.as_of_date)


def test_real_distribution(real):
    assert state_counts(real) == {"PAID": 1176, "PENDING": 46, "UNPAID": 16, "SHORT": 6, "OVER": 6}
    assert len(real) == 1250


def test_real_matches_expected_payment_state(real, saved_output):
    # 정답은 이 테스트(채점 쪽)에서만 읽는다. 엔진은 정답을 받지 않는다.
    labels = pd.read_csv(saved_output / "ground_truth" / "gt_invoice_labels.csv", dtype=str, keep_default_na=False)
    merged = real.merge(labels[["invoice_id", "scenario_code", "expected_payment_state", "actual_paid_amount"]],
                        on="invoice_id", validate="one_to_one")
    assert (merged["payment_state"] == merged["expected_payment_state"]).all()
    assert (merged["paid_amount"].astype(int) == merged["actual_paid_amount"].astype(int)).all()
    # T17: 기한이 지난 NORMAL 청구서는 모두 완납
    normal_due = merged[(merged["scenario_code"] == "NORMAL") & (merged["due_date"] < AS_OF)]
    assert len(normal_due) > 0 and (normal_due["payment_state"] == "PAID").all()
    # 결제 시나리오만 미결제·불일치가 된다 (청구 오류는 수납 상태를 바꾸지 않는다, 원칙 ②)
    bad = merged[merged["payment_state"].isin(["UNPAID", "SHORT", "OVER"])]
    assert set(bad["scenario_code"]) == {"UNPAID", "PAYMENT_MISMATCH"}
