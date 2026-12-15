"""[R03] 중복 청구 (설계서 3.9, 4.4).

중복된 줄은 각각 보면 수량·단가가 맞아서 항목별 비교(R01·R02)로는 찾을 수 없다.
그래서 청구서별로 charge_item 줄 수를 센다. 2줄 이상인 항목마다 DUPLICATE_CHARGE 1건
(line_id = 가장 나중에 들어간 줄). 수량·단가가 서로 다르면 근거에 '부분 중복'을 남긴다.
"""

from __future__ import annotations

from billing_check.codes import RuleCode
from billing_check.detection.data import DetectionData
from billing_check.detection.finding import Finding


def detect(data: DetectionData) -> list[Finding]:
    findings = []
    for view in data.views.values():
        by_item: dict[str, list[dict]] = {}
        for line in view.lines:
            by_item.setdefault(line["charge_item"], []).append(line)
        for item, lines in by_item.items():
            if len(lines) < 2:
                continue
            same = len({(int(x["billed_qty"]), int(x["applied_unit_price"])) for x in lines}) == 1
            findings.append(Finding(
                rule_code=RuleCode.R03, invoice_id=view.invoice_id, line_id=lines[-1]["line_id"],
                expected_value="1", actual_value=str(len(lines)), impact_amount=view.impact,
                evidence={
                    "billing_period": view.period.usage_month, "charge_item": item,
                    "line_ids": [x["line_id"] for x in lines], "line_nos": [int(x["line_no"]) for x in lines],
                    "billed_qtys": [int(x["billed_qty"]) for x in lines],
                    "unit_prices": [int(x["applied_unit_price"]) for x in lines],
                    "line_amounts": [int(x["line_amount"]) for x in lines],
                    "same_qty_and_price": same, "notes": [] if same else ["부분 중복"], **view.amounts(),
                },
            ))
    return sorted(findings, key=Finding.sort_key)
