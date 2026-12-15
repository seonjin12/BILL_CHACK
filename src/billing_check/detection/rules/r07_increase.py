"""[R07] 비정상 청구 증가 — 경고 (설계서 4.8).

같은 계약의 바로 전월 청구서가 있고, 당월 청구액이 전월의 150% 이상 **이고** 증가액이 50,000원 이상이면
ABNORMAL_INCREASE(WARNING) 1건. 비율은 정수로만 비교한다(당월 × 100 ≥ 전월 × 150).
다른 규칙이 끝난 뒤 실행하며, 같은 청구서에 R01~R04 ERROR가 있으면 '오류 동반 증가',
없으면 '실사용 증가 추정'으로 표시한다. 경고이므로 금액 영향은 0.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date

from billing_check.codes import CORRECTABLE_RULES, USAGE_ITEMS, RuleCode
from billing_check.detection.data import DetectionData
from billing_check.detection.finding import Finding

RATIO_PCT = 150  # 전월 대비 150% 이상 (= 50% 이상 증가)
MIN_INCREASE = 50_000  # 증가액 50,000원 이상
ERROR_ACCOMPANIED = "오류 동반 증가"
GENUINE_USAGE = "실사용 증가 추정 — 정정 불필요, 고객 안내 필요"


def previous_month_start(start: date) -> date:
    return date(start.year - (start.month == 1), (start.month - 2) % 12 + 1, 1)


def is_abnormal(previous_total: int, current_total: int) -> bool:
    return current_total * 100 >= previous_total * RATIO_PCT and current_total - previous_total >= MIN_INCREASE


def _change_pct(before: int, after: int) -> int | None:
    return None if before == 0 else (after - before) * 100 // before


def detect(data: DetectionData, billing_findings: Iterable[Finding] = ()) -> list[Finding]:
    """billing_findings: 같은 실행에서 먼저 나온 결과. R01~R04가 걸린 청구서를 '오류 동반'으로 표시한다."""
    related: dict[str, set[str]] = {}
    for f in billing_findings:
        if f.rule_code in CORRECTABLE_RULES:
            related.setdefault(f.invoice_id, set()).add(f.rule_code.value)

    findings = []
    for view in data.views.values():
        prev_start = previous_month_start(view.period.start)
        prev = data.invoice_by_contract_month.get((view.invoice["contract_id"], prev_start))
        if prev is None:
            continue  # 전월 청구서가 없으면 판정하지 않는다
        prev_total, cur_total = int(prev["total_amount"]), view.billed_total
        if not is_abnormal(prev_total, cur_total):
            continue
        prev_view = data.views[prev["invoice_id"]]
        usage_change = {}
        for item in USAGE_ITEMS:
            before = int(prev_view.source_usage[item]["quantity"])
            after = int(view.source_usage[item]["quantity"])
            usage_change[item.value] = {"previous": before, "current": after, "change_pct": _change_pct(before, after)}
        errors = sorted(related.get(view.invoice_id, set()))
        findings.append(Finding(
            rule_code=RuleCode.R07, invoice_id=view.invoice_id,
            expected_value=str(prev_total), actual_value=str(cur_total), impact_amount=0,
            evidence={
                "billing_period": view.period.usage_month, "previous_invoice_id": prev["invoice_id"],
                "previous_total": prev_total, "current_total": cur_total,
                "ratio_pct": cur_total * 100 // prev_total if prev_total else None,
                "increase": cur_total - prev_total, "threshold": {"ratio_pct": RATIO_PCT, "min_increase": MIN_INCREASE},
                "source_usage_change": usage_change, "recalculated_total": view.recalculated_total,
                "recalculated_matches_billed": view.impact == 0,
                "related_errors": errors, "assessment": ERROR_ACCOMPANIED if errors else GENUINE_USAGE,
            },
        ))
    return sorted(findings, key=Finding.sort_key)
