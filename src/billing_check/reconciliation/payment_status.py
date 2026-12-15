"""청구서별 수납 상태 판정 (설계서 3.7, S6).

입력은 **청구서·결제·기준일뿐**이다 (결정 C1). 청구 상세·사용량·정정·정답 데이터는 받지 않는다.
- 수납액: payment_status = SUCCESS인 결제 금액 합계. FAILED·CANCELLED는 더하지 않는다
- 대사 기준 금액: 원 청구서의 total_amount (정정 금액은 섞지 않는다)
- 기준일 이후(payment_date > 기준일)의 결제는 아직 일어나지 않은 것으로 보고 제외한다 (결정 C2)
- 허용 오차 0원. 금액은 파이썬 정수로만 더한다 (float 없음)

판정 (위에서부터 차례로):
    수납액 = 청구액                       → PAID    완납 (기한 후 납부도 PAID, 결정 C5)
    수납액 > 청구액                       → OVER    초과 (기한과 무관)
    납부기한 ≥ 기준일                     → PENDING 납부 대기 (기한 전 부분 납부 포함)
    수납액 = 0                            → UNPAID  미결제
    그 밖 (0 < 수납액 < 청구액)           → SHORT   부족

이 모듈은 결과를 계산해 돌려줄 뿐 청구서·결제·정정을 만들거나 바꾸지 않는다 (원칙 ②).
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date

import pandas as pd

from billing_check.codes import PaymentState, PaymentStatus

RESULT_COLUMNS = [
    "invoice_id", "due_date", "billed_amount", "paid_amount", "difference", "payment_state",
    "success_count", "failed_count", "days_overdue",
]
_INT_COLUMNS = ["billed_amount", "paid_amount", "difference", "success_count", "failed_count", "days_overdue"]


class ReconciliationInputError(ValueError):
    """대사에 쓸 수 없는 입력 (없는 청구서를 가리키는 결제, 빈 값 등)."""


def judge(billed: int, paid: int, due_date: date, as_of_date: date) -> PaymentState:
    """청구서 한 건의 수납 상태 (설계서 3.7 판정표)."""
    if paid == billed:
        return PaymentState.PAID
    if paid > billed:
        return PaymentState.OVER
    if due_date >= as_of_date:  # 납부기한 = 기준일이면 아직 기한 전
        return PaymentState.PENDING
    if paid == 0:
        return PaymentState.UNPAID
    return PaymentState.SHORT


def _as_date(value, what: str) -> date:
    if isinstance(value, pd.Timestamp):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str) and len(value) == 10:
        return date.fromisoformat(value)
    raise ReconciliationInputError(f"{what}이(가) 날짜가 아닙니다: {value!r}")


def _as_int(value, what: str) -> int:
    if value is None or value is pd.NA or isinstance(value, float | bool):
        raise ReconciliationInputError(f"{what}이(가) 정수가 아닙니다: {value!r}")
    return int(value)


def reconcile(invoices: pd.DataFrame, payments: pd.DataFrame, as_of_date: date) -> pd.DataFrame:
    """청구서별 수납 상태 표를 만든다 (invoice_id 순).

    invoices: invoice_id, due_date, total_amount 컬럼이 필요하다.
    payments: invoice_id, payment_date, payment_amount, payment_status 컬럼이 필요하다.
    """
    as_of = _as_date(as_of_date, "기준일")
    invoice_ids = list(invoices["invoice_id"])
    if len(set(invoice_ids)) != len(invoice_ids):
        raise ReconciliationInputError("invoice_id가 중복된 청구서가 있습니다")
    known = set(invoice_ids)

    paid: dict[str, int] = defaultdict(int)
    success: dict[str, int] = defaultdict(int)
    failed: dict[str, int] = defaultdict(int)
    allowed = {s.value for s in PaymentStatus}
    for row in payments[["invoice_id", "payment_date", "payment_amount", "payment_status"]].itertuples(index=False):
        if row.invoice_id not in known:
            raise ReconciliationInputError(f"없는 청구서를 가리키는 결제가 있습니다: {row.invoice_id}")
        if row.payment_status not in allowed:
            raise ReconciliationInputError(f"알 수 없는 결제 상태입니다: {row.payment_status!r}")
        if _as_date(row.payment_date, "결제일") > as_of:
            continue  # 기준일 이후 결제는 아직 일어나지 않은 것 (결정 C2)
        if row.payment_status == PaymentStatus.SUCCESS:
            paid[row.invoice_id] += _as_int(row.payment_amount, "결제 금액")
            success[row.invoice_id] += 1
        else:
            failed[row.invoice_id] += 1

    records = []
    for row in invoices[["invoice_id", "due_date", "total_amount"]].itertuples(index=False):
        billed = _as_int(row.total_amount, "청구액")
        due = _as_date(row.due_date, "납부기한")
        amount = paid[row.invoice_id]
        state = judge(billed, amount, due, as_of)
        overdue = (as_of - due).days if state in (PaymentState.UNPAID, PaymentState.SHORT) else None
        records.append({
            "invoice_id": row.invoice_id, "due_date": due, "billed_amount": billed, "paid_amount": amount,
            "difference": amount - billed, "payment_state": state.value,
            "success_count": success[row.invoice_id], "failed_count": failed[row.invoice_id], "days_overdue": overdue,
        })

    result = pd.DataFrame(records, columns=RESULT_COLUMNS)
    for col in _INT_COLUMNS:
        result[col] = pd.array(list(result[col]), dtype="Int64")
    result["due_date"] = result["due_date"].astype(object)
    return result.sort_values("invoice_id", kind="stable").reset_index(drop=True)


def state_counts(result: pd.DataFrame) -> dict[str, int]:
    """상태별 건수 (판정표 순서, 0건 포함)."""
    counts = result["payment_state"].value_counts()
    return {s.value: int(counts.get(s.value, 0)) for s in PaymentState}
