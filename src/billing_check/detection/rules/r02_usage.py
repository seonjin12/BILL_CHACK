"""[R02] 사용량 오류 (설계서 4.3).

청구 상세(API_CALL·STORAGE)의 billed_qty를 같은 계약·기간·유형의 원천 사용량(usage_records.quantity)과
비교한다. 다르면 그 줄에 USAGE_MISMATCH 1건. 정확히 2배이면 근거에 '중복 적재 의심'을 남긴다.
"""

from __future__ import annotations

from billing_check.codes import USAGE_ITEMS, ChargeItem, RuleCode
from billing_check.detection.data import DetectionData
from billing_check.detection.finding import Finding
from billing_check.detection.rules._common import iso


def detect(data: DetectionData) -> list[Finding]:
    findings = []
    for view in data.views.values():
        for line in view.lines:
            item = ChargeItem(line["charge_item"])
            if item not in USAGE_ITEMS:
                continue
            source = view.source_usage[item]
            source_qty, billed_qty = int(source["quantity"]), int(line["billed_qty"])
            if billed_qty == source_qty:
                continue
            doubled = source_qty > 0 and billed_qty == source_qty * 2
            findings.append(Finding(
                rule_code=RuleCode.R02, invoice_id=view.invoice_id, line_id=line["line_id"],
                expected_value=str(source_qty), actual_value=str(billed_qty), impact_amount=view.impact,
                evidence={
                    "billing_period": view.period.usage_month, "charge_item": item.value, "line_no": int(line["line_no"]),
                    "usage_id": source["usage_id"], "collected_at": iso(source["collected_at"]),
                    "source_qty": source_qty, "billed_qty": billed_qty, "qty_difference": billed_qty - source_qty,
                    "notes": ["중복 적재 의심"] if doubled else [], **view.amounts(),
                },
            ))
    return sorted(findings, key=Finding.sort_key)
