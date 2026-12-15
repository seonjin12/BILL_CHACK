"""고객에게 보여 줄 설명 문장 (설계서 STEP 4 '고객 제공 근거', S7-f).

문장은 Finding의 근거(evidence) 값만으로 만든다. 다른 데이터를 다시 읽지 않으므로
DB에 저장된 근거만 있어도 같은 문장을 다시 만들 수 있다.
"""

from __future__ import annotations

from dataclasses import replace

from billing_check.codes import RuleCode
from billing_check.detection.finding import Finding

ITEM = {"BASE_FEE": "기본료", "API_CALL": "API 호출", "STORAGE": "저장공간"}
UNIT = {"BASE_FEE": "개월", "API_CALL": "건", "STORAGE": "GB"}
METHOD = {"CARD": "카드", "BANK_TRANSFER": "계좌이체", "AUTO_DEBIT": "자동이체"}
STATUS = {"SUCCESS": "성공", "FAILED": "실패", "CANCELLED": "취소"}


def won(v: int) -> str:
    return f"{v:,}원"


def signed(v: int) -> str:
    return f"{v:+,}원"


def _recalc(ev: dict) -> str:
    return f"원천 데이터로 다시 계산한 금액 {won(ev['recalculated_total'])}(청구 {won(ev['billed_total'])}, 차이 {signed(ev['impact_amount'])})"


def _rate(r: dict | None, item: str) -> str:
    if r is None or "unit_price" not in r:
        return f"{(r or {}).get('rate_id', '?')}(요율표에 없음)"
    tail = f", {r['effective_to']} 종료" if r.get("effective_to") else ""
    return f"{r['rate_id']}(단가 {r['unit_price']:,}원, 무료 {r['included_qty']:,}{UNIT[item]}, {r['effective_from']} 적용{tail})"


def _r01(ev: dict) -> str:
    item = ev["charge_item"]
    out = " — 기간 외 요율 적용" if ev["out_of_period_rate"] else ""
    return (f"청구 기간 {ev['billing_period']} {ITEM[item]} 항목: 유효 요율은 {_rate(ev['effective_rate'], item)}이나, "
            f"실제로는 요율 {ev['applied_rate']['rate_id']}로 단가 {ev['applied_unit_price']:,}원·"
            f"무료 {ev['applied_included_qty']:,}{UNIT[item]}이 적용됨{out}. "
            f"과금 수량 {ev['billable_qty']:,}{UNIT[item]}. {_recalc(ev)}")


def _r02(ev: dict) -> str:
    item = ev["charge_item"]
    note = ", 중복 적재 의심" if "중복 적재 의심" in ev["notes"] else ""
    return (f"계량 시스템 집계 {ITEM[item]} 사용량 {ev['source_qty']:,}{UNIT[item]}(집계 {ev['collected_at'][:16]}) / "
            f"청구 반영 {ev['billed_qty']:,}{UNIT[item]}. 차이 {ev['qty_difference']:+,}{UNIT[item]}{note}. {_recalc(ev)}")


def _r03(ev: dict) -> str:
    item = ev["charge_item"]
    nos = ", ".join(str(n) for n in ev["line_nos"])
    if ev["same_qty_and_price"]:
        detail = f"동일 수량 {ev['billed_qtys'][0]:,}{UNIT[item]}, 단가 {ev['unit_prices'][0]:,}원"
    else:
        detail = "수량·단가가 서로 다름 — 부분 중복, 사용량 오류(R02) 결과와 함께 확인"
    return f"{ITEM[item]} 항목이 line_no {nos}에 중복 기재({detail}). 항목별 1줄만 인정해 {_recalc(ev)}"


def _r04(ev: dict) -> str:
    kind = "과소 청구(추가 청구 대상)" if ev["impact_amount"] < 0 else "과다 청구(감액 대상)"
    return (f"계약 {ev['contract_id']} 할인율 {ev['contract_discount_pct']}%(계약 기준) / 청구 적용 "
            f"{ev['applied_discount_pct']}%. 할인 금액 차이 {won(abs(ev['discount_difference']))}, "
            f"부가세 포함 {won(abs(ev['impact_amount']))} {kind}. 재계산 금액 {won(ev['recalculated_total'])}")


def _payments(ps: list[dict]) -> str:
    return ", ".join(f"{p['payment_date'][5:]} {METHOD.get(p['payment_method'], p['payment_method'])} "
                     f"{won(p['payment_amount'])}({STATUS.get(p['payment_status'], p['payment_status'])})" for p in ps)


def _r05(ev: dict) -> str:
    history = (f"결제 내역: {_payments(ev['failed_payments'])}, 성공 결제 없음" if ev["failed_payments"]
               else "결제 내역 없음")
    return (f"청구 {won(ev['billed_total'])} / 납부기한 {ev['due_date']} / {history}. "
            f"미수 {won(ev['outstanding_amount'])}, 기한 경과 {ev['days_overdue']}일 ({ev['cause']})")


def _r06(ev: dict) -> str:
    ps = ev["success_payments"]
    head = f"청구 {won(ev['billed_total'])} / 성공 결제 {len(ps)}건({_payments(ps)}) 합계 {won(ev['paid_amount'])}"
    if ev["kind"] == "초과":
        note = ", 이중 결제 의심 — 환불 대상" if "이중 결제 의심" in ev["notes"] else " — 환불 또는 다음 청구 차감 대상"
        return f"{head} / 초과 {won(ev['difference'])}{note}"
    return f"{head} / 부족 {won(-ev['difference'])}, 기한 경과 {ev['days_overdue']}일"


def _r07(ev: dict) -> str:
    usage = ", ".join(f"{ITEM[k]} {v['previous']:,} → {v['current']:,}{UNIT[k]}"
                      + (f"({v['change_pct']:+}%)" if v["change_pct"] is not None else "")
                      for k, v in sorted(ev["source_usage_change"].items(), key=lambda kv: list(ITEM).index(kv[0])))
    # ↑ DB(JSONB)는 키 순서를 바꿔 저장하므로 항목 순서(기본료 → API → 저장공간)를 고정한다
    head = (f"청구 금액이 전월 {won(ev['previous_total'])}에서 {won(ev['current_total'])}으로 증가"
            f"(전월의 {ev['ratio_pct']}%, {signed(ev['increase'])}). 원천 사용량: {usage}. ")
    if ev["related_errors"]:
        return head + f"같은 청구서에서 {', '.join(ev['related_errors'])} 오류가 함께 발견됨 → 오류 동반 증가"
    match = "일치" if ev["recalculated_matches_billed"] else "불일치"
    return head + f"원천 사용량과 계약 요율로 다시 계산한 금액 {won(ev['recalculated_total'])}이 청구액과 {match} → 실사용 증가 추정, 정정 불필요"


EXPLAIN = {RuleCode.R01: _r01, RuleCode.R02: _r02, RuleCode.R03: _r03, RuleCode.R04: _r04,
           RuleCode.R05: _r05, RuleCode.R06: _r06, RuleCode.R07: _r07}


def explain(finding: Finding) -> str:
    return EXPLAIN[finding.rule_code](finding.evidence)


def with_explanation(finding: Finding) -> Finding:
    return replace(finding, evidence={**finding.evidence, "explanation": explain(finding)})
