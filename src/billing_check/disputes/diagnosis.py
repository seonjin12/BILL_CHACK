"""이의제기 진단 (S9 결정 F1·F2).

고객이 고른 유형(dispute_type)이 아니라 **데이터**로 판단한다:
저장된 최신 탐지 결과 + 해당 청구서의 원천 재계산 내역 + 결제 대사 결과.
진단은 읽기만 하며 아무것도 바꾸지 않는다. 정답 데이터는 읽지 않는다.

결론 (위에서부터):
  ① 청구 오류(R01~R04 ERROR)가 있음        → 정정 필요. 정정 금액 = 재계산 금액 − 청구액, 대표 사유는 R01→R04 순
  ② 청구 정상 + 초과 수납(R06, 수납 > 청구) → 초과 수납 환불 안내
  ③ 청구 정상 + 미결제·부족 납부            → 수납 안내
  ④ 그 밖                                   → 청구 정상, 계산 근거 안내 (R07 경고가 있으면 사용량 근거 포함)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

import pandas as pd
import psycopg

from billing_check.codes import CORRECTABLE_RULES, RULE_REASON, DisputeConclusion, PaymentState, RuleCode
from billing_check.detection.data import DetectionData, InvoiceView

ITEM = {"BASE_FEE": "기본료", "API_CALL": "API", "STORAGE": "저장공간"}
UNIT = {"API_CALL": "건", "STORAGE": "GB"}


class DiagnosisError(RuntimeError):
    """진단할 수 없음 (탐지 결과 없음, 탐지 결과가 지금 데이터와 맞지 않음, 없는 이의제기)."""


@dataclass
class DiagnosisContext:
    """여러 이의제기를 진단할 때 한 번만 만드는 입력 묶음."""

    data: DetectionData
    disputes: dict[str, dict[str, Any]]
    run_id: str
    detections: list[dict[str, Any]]  # 이 실행의 탐지 결과 (detection_id, rule_code, invoice_id, severity, impact_amount, evidence)

    @classmethod
    def from_db(cls, conn: psycopg.Connection, as_of_date: date) -> DiagnosisContext:
        from billing_check.db.loader import export_app_frames
        from billing_check.validation.loading import load_app_frames

        run = conn.execute("SELECT max(run_id) FROM detection_results").fetchone()[0]
        if run is None:
            raise DiagnosisError("탐지 결과가 없습니다. 먼저 scripts/run_detection.py를 실행하세요.")
        cur = conn.execute(
            """SELECT detection_id, rule_code, invoice_id, line_id, severity, impact_amount, evidence
               FROM detection_results WHERE run_id = %s ORDER BY detection_id""", (run,))
        cols = [c.name for c in cur.description]
        detections = [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]
        loaded = load_app_frames(export_app_frames(conn))
        if len(loaded.format_violations):
            raise DiagnosisError("DB 데이터 형식 오류가 있어 진단할 수 없습니다")
        return cls.from_tables(loaded.tables, as_of_date, run, detections)

    @classmethod
    def from_tables(cls, tables: dict[str, pd.DataFrame], as_of_date: date, run_id: str,
                    detections: list[dict[str, Any]]) -> DiagnosisContext:
        disputes = {r["dispute_id"]: r for r in tables["disputes"].to_dict("records")} if "disputes" in tables else {}
        return cls(DetectionData(tables, as_of_date), disputes, run_id, detections)

    def findings_for(self, invoice_id: str) -> list[dict[str, Any]]:
        return sorted((d for d in self.detections if d["invoice_id"] == invoice_id),
                      key=lambda d: (d["rule_code"], d["detection_id"]))


@dataclass
class Diagnosis:
    dispute_id: str
    invoice_id: str
    dispute_type: str
    run_id: str
    conclusion: DisputeConclusion
    reason_code: str | None
    correction_amount: int  # 정정 필요일 때 재계산 − 청구액 (음수 = 감액)
    refund_amount: int  # 초과 수납 환불 안내 금액
    detection_id: str | None  # 정정(S10)에 쓸 대표 탐지 결과
    billed_total: int
    recalculated_total: int
    paid_amount: int
    payment_state: str
    findings: list[dict[str, Any]] = field(default_factory=list)  # (rule_code, detection_id, explanation)
    calculation_basis: str = ""
    customer_message: str = ""

    @property
    def needs_correction(self) -> bool:
        return self.conclusion is DisputeConclusion.CORRECTION_REQUIRED


def _sentence(text: str) -> str:
    """설명 문장 끝에 마침표를 붙인다 (이미 있으면 그대로)."""
    text = (text or "").strip()
    return text if not text or text.endswith(".") else text + "."


def calculation_basis(view: InvoiceView) -> str:
    """원천 데이터로 다시 계산한 청구서 전체의 계산 근거 문장."""
    parts = []
    for line in view.priced.lines:
        name = ITEM[line.charge_item.value]
        if line.charge_item.value == "BASE_FEE":
            parts.append(f"{name} {line.line_amount:,}원")
        elif line.qty <= line.included_qty:  # "(41 − 50) × 400원 = 0원"처럼 틀린 식이 되지 않게 말로 쓴다
            unit = UNIT[line.charge_item.value]
            parts.append(f"{name} {line.qty:,}{unit}, 무료 {line.included_qty:,}{unit} 이내 = {line.line_amount:,}원")
        else:
            parts.append(f"{name} ({line.qty:,} − {line.included_qty:,}) × {line.unit_price:,}원 = {line.line_amount:,}원")
    a = view.priced.amount
    rates = "·".join(line.rate_id for line in view.priced.lines)
    return (" + ".join(parts) + f" → 할인 전 {a.subtotal_amount:,}원 − 할인 {a.discount_pct}% {a.discount_amount:,}원 = "
            f"공급가액 {a.supply_amount:,}원 + 부가세 {a.vat_amount:,}원 = 합계 {a.total_amount:,}원 [요율 {rates}]")


def diagnose(ctx: DiagnosisContext, dispute_id: str) -> Diagnosis:
    dispute = ctx.disputes.get(dispute_id)
    if dispute is None:
        raise DiagnosisError(f"이의제기 {dispute_id}가 없습니다")
    iid = dispute["invoice_id"]
    view = ctx.data.views[iid]
    rec = ctx.data.reconciliation[iid]
    findings = ctx.findings_for(iid)
    billing = [f for f in findings if RuleCode(f["rule_code"]) in CORRECTABLE_RULES]

    # 저장된 탐지 결과가 지금 데이터와 맞는지 확인 (데이터를 다시 적재했는데 탐지를 다시 안 돌린 경우 등)
    if billing and any(int(f["impact_amount"]) != view.impact for f in billing):
        raise DiagnosisError(f"{iid}: 저장된 탐지 결과({ctx.run_id})의 금액이 지금 재계산과 다릅니다. 탐지를 다시 실행하세요.")
    if not billing and view.impact != 0:
        raise DiagnosisError(f"{iid}: 재계산 금액이 청구액과 다른데 탐지 결과({ctx.run_id})에 청구 오류가 없습니다. 탐지를 다시 실행하세요.")

    billed, recalculated = view.billed_total, view.recalculated_total
    paid, state = int(rec["paid_amount"]), PaymentState(rec["payment_state"])
    basis = calculation_basis(view)
    summary = [{"rule_code": f["rule_code"], "detection_id": f["detection_id"],
                "explanation": (f["evidence"] or {}).get("explanation", "")} for f in findings]
    reason, correction, refund, detection_id = None, 0, 0, None

    if billing:
        conclusion = DisputeConclusion.CORRECTION_REQUIRED
        first = billing[0]
        reason, correction, detection_id = RULE_REASON[RuleCode(first["rule_code"])].value, recalculated - billed, first["detection_id"]
        kind = "감액" if correction < 0 else "추가 청구"
        message = (f"확인 결과 청구 오류가 있습니다. {_sentence((first['evidence'] or {}).get('explanation', ''))} "
                   f"정정 금액 {correction:+,}원({kind}) — 정정 승인 후 처리됩니다. 정상 계산: {basis}")
    elif state is PaymentState.OVER:
        conclusion, refund = DisputeConclusion.OVERPAYMENT_REFUND, paid - billed
        r06 = next((f for f in findings if f["rule_code"] == "R06"), None)
        detail = _sentence(r06["evidence"].get("explanation", "")) if r06 else ""
        message = (f"청구 금액 {billed:,}원은 정상입니다(계산: {basis}). 다만 결제가 {paid:,}원 들어와 "
                   f"{refund:,}원이 초과 수납되었습니다. {detail} 초과 금액 {refund:,}원을 환불 안내합니다.")
    elif state in (PaymentState.UNPAID, PaymentState.SHORT):
        conclusion = DisputeConclusion.PAYMENT_FOLLOW_UP
        message = (f"청구 금액 {billed:,}원은 정상입니다(계산: {basis}). 기준일 현재 수납액은 {paid:,}원으로 "
                   f"{billed - paid:,}원이 남아 있어 납부를 안내합니다.")
    else:
        conclusion = DisputeConclusion.NO_BILLING_ERROR
        r07 = next((f for f in findings if f["rule_code"] == "R07"), None)
        usage = f" 사용량 확인: {_sentence(r07['evidence'].get('explanation', ''))}" if r07 else ""
        message = f"청구 금액 {billed:,}원은 계약 요율과 원천 사용량으로 다시 계산한 금액과 같아 정상입니다. 계산 근거: {basis}.{usage}"

    return Diagnosis(
        dispute_id=dispute_id, invoice_id=iid, dispute_type=dispute["dispute_type"], run_id=ctx.run_id,
        conclusion=conclusion, reason_code=reason, correction_amount=correction, refund_amount=refund,
        detection_id=detection_id, billed_total=billed, recalculated_total=recalculated, paid_amount=paid,
        payment_state=state.value, findings=summary, calculation_basis=basis, customer_message=message,
    )
