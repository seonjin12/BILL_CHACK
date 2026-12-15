"""[R04] 과소 청구 — 할인율 과다 적용 (설계서 4.5).

청구서의 applied_discount_pct를 계약의 discount_pct와 비교한다. 다르면 DISCOUNT_MISMATCH 1건.
방향(과다·과소)은 금액 영향의 부호로 판단한다 (재계산 금액 > 청구액이면 과소).
"""

from __future__ import annotations

from billing_check.codes import RuleCode, direction_of
from billing_check.detection.data import DetectionData
from billing_check.detection.finding import Finding


def detect(data: DetectionData) -> list[Finding]:
    findings = []
    for view in data.views.values():
        applied, contracted = int(view.invoice["applied_discount_pct"]), int(view.contract["discount_pct"])
        if applied == contracted:
            continue
        direction = direction_of(view.impact)
        findings.append(Finding(
            rule_code=RuleCode.R04, invoice_id=view.invoice_id,
            expected_value=str(contracted), actual_value=str(applied), impact_amount=view.impact,
            evidence={
                "billing_period": view.period.usage_month, "contract_id": view.contract["contract_id"],
                "contract_discount_pct": contracted, "applied_discount_pct": applied,
                "subtotal_amount": int(view.invoice["subtotal_amount"]),
                "billed_discount_amount": int(view.invoice["discount_amount"]),
                "recalculated_discount_amount": view.priced.amount.discount_amount,
                "discount_difference": int(view.invoice["discount_amount"]) - view.priced.amount.discount_amount,
                "direction": direction.value if direction else None, **view.amounts(),
            },
        ))
    return sorted(findings, key=Finding.sort_key)
