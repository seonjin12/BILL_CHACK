"""[R01] 요율 오류 (설계서 4.2).

청구 상세마다 청구 기간에 유효한 요율(3.6)을 찾아 ① rate_id ② 단가 ③ 무료 제공량을 비교한다.
하나라도 다르면 그 줄에 RATE_MISMATCH 1건. 적용된 요율의 적용 기간이 청구 기간을 벗어나면
근거에 '기간 외 요율 적용'을 남긴다.
"""

from __future__ import annotations

from billing_check.billing.rates import find_effective_rate
from billing_check.codes import ChargeItem, RuleCode
from billing_check.detection.data import DetectionData
from billing_check.detection.finding import Finding
from billing_check.detection.rules._common import rate_info


def detect(data: DetectionData) -> list[Finding]:
    findings = []
    for view in data.views.values():
        for line in view.lines:
            item = ChargeItem(line["charge_item"])
            effective = find_effective_rate(data.rates, view.plan_id, item, view.period)
            applied = data.rates_by_id.get(line["rate_id"])
            price, included = int(line["applied_unit_price"]), int(line["applied_included_qty"])
            mismatched = [name for name, bad in (
                ("rate_id", line["rate_id"] != effective.rate_id),
                ("unit_price", price != effective.unit_price),
                ("included_qty", included != effective.included_qty),
            ) if bad]
            if not mismatched:
                continue
            # 기대값·실제값: 단가가 다르면 단가, 아니면 무료 제공량, 둘 다 같으면 rate_id
            if "unit_price" in mismatched:
                expected, actual = str(effective.unit_price), str(price)
            elif "included_qty" in mismatched:
                expected, actual = str(effective.included_qty), str(included)
            else:
                expected, actual = effective.rate_id, str(line["rate_id"])
            out_of_period = applied is not None and not applied.covers(view.period)
            notes = ["기간 외 요율 적용"] if out_of_period else []
            findings.append(Finding(
                rule_code=RuleCode.R01, invoice_id=view.invoice_id, line_id=line["line_id"],
                expected_value=expected, actual_value=actual, impact_amount=view.impact,
                evidence={
                    "billing_period": view.period.usage_month, "plan_id": view.plan_id.value, "charge_item": item.value,
                    "line_no": int(line["line_no"]), "billable_qty": int(line["billable_qty"]),
                    "applied_rate": rate_info(applied) or {"rate_id": line["rate_id"]},
                    "applied_unit_price": price, "applied_included_qty": included,
                    "effective_rate": rate_info(effective), "mismatched_fields": mismatched,
                    "out_of_period_rate": out_of_period, "notes": notes, **view.amounts(),
                },
            ))
    return sorted(findings, key=Finding.sort_key)
