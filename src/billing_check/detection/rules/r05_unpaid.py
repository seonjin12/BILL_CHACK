"""[R05] 미결제 (설계서 4.6).

S6 정산·대사 결과가 UNPAID(납부기한 < 기준일이고 성공 결제 0원)인 청구서마다 UNPAID 1건.
FAILED 결제가 있으면 '결제 실패 후 미납', 없으면 '결제 시도 없음'.
금액 영향 = 0 − 청구액 (음수 = 덜 받음). 수납 문제라 청구 정정 대상이 아니다.
"""

from __future__ import annotations

from billing_check.codes import PaymentState, PaymentStatus, RuleCode
from billing_check.detection.data import DetectionData
from billing_check.detection.finding import Finding
from billing_check.detection.rules._common import iso, payment_info


def detect(data: DetectionData) -> list[Finding]:
    findings = []
    for iid, rec in data.reconciliation.items():
        if rec["payment_state"] != PaymentState.UNPAID:
            continue
        payments = data.payments_by_invoice.get(iid, ())
        failed = [p for p in payments if p["payment_status"] != PaymentStatus.SUCCESS]
        billed = int(rec["billed_amount"])
        findings.append(Finding(
            rule_code=RuleCode.R05, invoice_id=iid,
            expected_value=str(billed), actual_value=str(int(rec["paid_amount"])), impact_amount=int(rec["difference"]),
            evidence={
                "billed_total": billed, "paid_amount": int(rec["paid_amount"]), "due_date": iso(rec["due_date"]),
                "as_of_date": iso(data.as_of_date), "days_overdue": int(rec["days_overdue"]),
                "failed_payments": [payment_info(p) for p in failed],
                "cause": "결제 실패 후 미납" if failed else "결제 시도 없음",
                "outstanding_amount": billed,
            },
        ))
    return sorted(findings, key=Finding.sort_key)
