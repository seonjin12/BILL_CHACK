"""[R06] 결제 불일치 (설계서 4.7).

S6 정산·대사 결과가 SHORT(기한이 지났는데 일부만 납부) 또는 OVER(청구액보다 많이 납부)인 청구서마다 1건.
금액 영향 = 수납액 − 청구액. 초과 금액이 청구액과 같고 성공 결제가 2건이면 '이중 결제 의심'.
수납 문제라 청구 정정 대상이 아니다.
"""

from __future__ import annotations

from billing_check.codes import PaymentState, PaymentStatus, RuleCode
from billing_check.detection.data import DetectionData
from billing_check.detection.finding import Finding
from billing_check.detection.rules._common import iso, payment_info

KIND = {PaymentState.SHORT: "부족", PaymentState.OVER: "초과"}


def detect(data: DetectionData) -> list[Finding]:
    findings = []
    for iid, rec in data.reconciliation.items():
        state = PaymentState(rec["payment_state"])
        if state not in KIND:
            continue
        payments = data.payments_by_invoice.get(iid, ())
        success = [p for p in payments if p["payment_status"] == PaymentStatus.SUCCESS and p["payment_date"] <= data.as_of_date]
        billed, paid, diff = int(rec["billed_amount"]), int(rec["paid_amount"]), int(rec["difference"])
        double = state is PaymentState.OVER and diff == billed and len(success) == 2
        findings.append(Finding(
            rule_code=RuleCode.R06, invoice_id=iid,
            expected_value=str(billed), actual_value=str(paid), impact_amount=diff,
            evidence={
                "billed_total": billed, "paid_amount": paid, "difference": diff, "kind": KIND[state],
                "payment_state": state.value, "due_date": iso(rec["due_date"]), "as_of_date": iso(data.as_of_date),
                "days_overdue": None if rec["days_overdue"] is None else int(rec["days_overdue"]),
                "success_payments": [payment_info(p) for p in success],
                "notes": ["이중 결제 의심"] if double else [],
            },
        ))
    return sorted(findings, key=Finding.sort_key)
