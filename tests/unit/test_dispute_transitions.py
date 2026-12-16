"""S9 이의제기 — 상태 전이표, 진단(결론 4종), 이의제기 채점 단위 테스트. DB를 쓰지 않는다."""

from datetime import date

import pandas as pd
import pytest
from detection_world import World

from billing_check.codes import (
    ALLOWED_TRANSITIONS,
    DisputeConclusion,
    DisputeStatus,
    EntityType,
    is_allowed_transition,
)
from billing_check.detection.data import DetectionData
from billing_check.detection.runner import data_from_loaded, detect_all
from billing_check.disputes.diagnosis import DiagnosisContext, DiagnosisError, diagnose
from billing_check.evaluation.scorer import score_disputes
from billing_check.evaluation.source import load_dispute_expectations
from billing_check.validation.loading import load_app_data

AS_OF = date(2026, 11, 20)
S = DisputeStatus


# ---------------------------------------------------------------- 상태 전이표


@pytest.mark.parametrize(("frm", "to"), [
    (None, S.RECEIVED), (S.RECEIVED, S.IN_REVIEW), (S.IN_REVIEW, S.RESOLVED_CORRECTED), (S.IN_REVIEW, S.RESOLVED_NO_ERROR),
])
def test_allowed(frm, to):
    assert is_allowed_transition(EntityType.DISPUTE, frm, to)


@pytest.mark.parametrize(("frm", "to"), [
    (S.RECEIVED, S.RESOLVED_NO_ERROR),  # 검토 없이 종결
    (S.RECEIVED, S.RESOLVED_CORRECTED),
    (None, S.IN_REVIEW),  # 접수 없이 검토
    (S.IN_REVIEW, S.RECEIVED),  # 되돌리기
    (S.RESOLVED_NO_ERROR, S.IN_REVIEW),  # 종결 후 재개
    (S.RESOLVED_CORRECTED, S.RESOLVED_NO_ERROR),
    (S.RECEIVED, S.RECEIVED),
])
def test_forbidden(frm, to):
    assert not is_allowed_transition(EntityType.DISPUTE, frm, to)


def test_resolved_states_are_final():
    assert ALLOWED_TRANSITIONS[EntityType.DISPUTE][S.RESOLVED_CORRECTED] == frozenset()
    assert ALLOWED_TRANSITIONS[EntityType.DISPUTE][S.RESOLVED_NO_ERROR] == frozenset()


# ---------------------------------------------------------------- 진단 (손 예시)


@pytest.fixture
def world(hand_examples):
    return World(hand_examples["rate_card"])


def context(world: World, disputes: list[tuple[str, str, str]], *, detections=None) -> DiagnosisContext:
    tables = world.tables()
    tables["disputes"] = pd.DataFrame(disputes, columns=["dispute_id", "invoice_id", "dispute_type"])
    if detections is None:
        findings = detect_all(DetectionData(world.tables(), AS_OF))
        detections = [{"detection_id": f"DET{i:06d}", "rule_code": f.rule_code.value, "invoice_id": f.invoice_id,
                       "severity": f.severity.value, "impact_amount": f.impact_amount, "evidence": f.evidence}
                      for i, f in enumerate(findings, start=1)]
    return DiagnosisContext.from_tables(tables, AS_OF, "RUN-TEST-01", detections)


def basic_4_4(world, month="2026-08", **kw):
    """설계서 4.4의 정상 금액 116,600원 청구서 (8월분 → 납부기한 09-25)."""
    return world.add_invoice("BASIC", 0, month, {"API_CALL": 25000, "STORAGE": 12}, **kw)


def doubled_api(world, normal_iid):
    """정상 청구서의 청구 상세에서 API 수량만 2배로 적은 청구 상세."""
    out = []
    for r in world.lines_of(normal_iid):
        qty = r["billed_qty"] * (2 if r["charge_item"] == "API_CALL" else 1)
        out.append({"charge_item": r["charge_item"], "qty": qty, "included_qty": r["applied_included_qty"],
                    "unit_price": r["applied_unit_price"], "rate_id": r["rate_id"]})
    return out


def test_correction_required_ignores_customer_type(world):
    """고객은 '금액이 많다(AMOUNT_HIGH)'를 골랐지만 데이터상 원인은 사용량 오류 → 사용량 오류로 진단."""
    normal = basic_4_4(world, "2026-07")
    wrong = basic_4_4(world, "2026-08", billed_lines=doubled_api(world, normal))
    world.add_payment(wrong, "2026-09-20", world.total_of(wrong))
    d = diagnose(context(world, [("DSP00001", wrong, "AMOUNT_HIGH")]), "DSP00001")
    assert d.conclusion is DisputeConclusion.CORRECTION_REQUIRED and d.needs_correction
    assert d.reason_code == "USAGE_ERROR"
    assert d.recalculated_total == 116_600
    assert d.correction_amount == 116_600 - world.total_of(wrong) < 0
    assert d.detection_id is not None and d.refund_amount == 0
    assert "청구 오류가 있습니다" in d.customer_message and "합계 116,600원" in d.customer_message


def test_several_errors_use_first_rule_as_reason(world):
    """사용량 오류(R02)와 할인 오류(R04)가 함께 있으면 대표 사유는 R02, 정정 금액은 청구서 전체 차이."""
    normal = basic_4_4(world, "2026-07")
    wrong = world.add_invoice("BASIC", 10, "2026-08", {"API_CALL": 25000, "STORAGE": 12},
                              billed_lines=doubled_api(world, normal), billed_discount_pct=15)
    world.add_payment(wrong, "2026-09-20", world.total_of(wrong))
    d = diagnose(context(world, [("DSP00001", wrong, "OTHER")]), "DSP00001")
    rules = [f["rule_code"] for f in d.findings]
    assert {"R02", "R04"} <= set(rules)
    assert d.reason_code == "USAGE_ERROR"
    assert d.correction_amount == d.recalculated_total - d.billed_total


def test_overpayment_refund(world):
    iid = basic_4_4(world)
    world.add_payment(iid, "2026-09-20", 116_600, method="BANK_TRANSFER")
    world.add_payment(iid, "2026-09-21", 116_600)
    d = diagnose(context(world, [("DSP00001", iid, "PAYMENT")]), "DSP00001")
    assert d.conclusion is DisputeConclusion.OVERPAYMENT_REFUND and not d.needs_correction
    assert (d.refund_amount, d.correction_amount, d.reason_code) == (116_600, 0, None)
    assert d.payment_state == "OVER" and "환불 안내" in d.customer_message


def test_payment_follow_up(world):
    iid = basic_4_4(world)  # 납부기한 09-25, 결제 없음 → 기준일 현재 미납
    d = diagnose(context(world, [("DSP00001", iid, "AMOUNT_HIGH")]), "DSP00001")
    assert d.conclusion is DisputeConclusion.PAYMENT_FOLLOW_UP and not d.needs_correction
    assert d.payment_state == "UNPAID" and "116,600원이 남아" in d.customer_message


def test_no_billing_error_explains_calculation(world):
    iid = basic_4_4(world)
    world.add_payment(iid, "2026-09-20", 116_600)
    d = diagnose(context(world, [("DSP00001", iid, "AMOUNT_HIGH")]), "DSP00001")
    assert d.conclusion is DisputeConclusion.NO_BILLING_ERROR
    assert (d.correction_amount, d.refund_amount, d.detection_id) == (0, 0, None)
    assert "합계 116,600원" in d.calculation_basis and d.calculation_basis in d.customer_message


def test_stale_detections_are_refused(world):
    """재계산과 청구액이 다른데 저장된 탐지 결과에 오류가 없으면(탐지를 다시 안 돌림) 진단하지 않는다."""
    normal = basic_4_4(world, "2026-07")
    wrong = basic_4_4(world, "2026-08", billed_lines=doubled_api(world, normal))
    ctx = context(world, [("DSP00001", wrong, "USAGE_DOUBT")], detections=[])
    with pytest.raises(DiagnosisError, match="탐지를 다시 실행"):
        diagnose(ctx, "DSP00001")
    with pytest.raises(DiagnosisError, match="없습니다"):
        diagnose(ctx, "DSP09999")


# ---------------------------------------------------------------- 실제 15건 (파일 데이터)


@pytest.fixture(scope="module")
def real(saved_output):
    loaded = load_app_data(saved_output / "app_data")
    data = data_from_loaded(loaded, AS_OF)
    findings = detect_all(data)
    detections = [{"detection_id": f"DET{i:06d}", "rule_code": f.rule_code.value, "invoice_id": f.invoice_id,
                   "severity": f.severity.value, "impact_amount": f.impact_amount, "evidence": f.evidence}
                  for i, f in enumerate(findings, start=1)]
    ctx = DiagnosisContext.from_tables(loaded.tables, AS_OF, "RUN-TEST-01", detections)
    return {d: diagnose(ctx, d) for d in sorted(ctx.disputes)}


def as_frame(diagnoses) -> pd.DataFrame:
    return pd.DataFrame([{"dispute_id": d.dispute_id, "invoice_id": d.invoice_id, "conclusion": d.conclusion.value,
                          "reason_code": d.reason_code or "", "correction_amount": d.correction_amount,
                          "refund_amount": d.refund_amount} for d in diagnoses.values()]).set_index("dispute_id")


def test_real_15_match_expectations(real, saved_output):
    """설계서 5.6: 15건 모두 기대 결론·사유·정정 금액·환불 금액과 일치 (진단은 정답을 읽지 않고, 비교만 여기서)."""
    expectations = load_dispute_expectations(saved_output / "ground_truth")
    statuses = {d: (x.invoice_id, "IN_REVIEW" if x.needs_correction else "RESOLVED_NO_ERROR") for d, x in real.items()}
    conclusion, status = score_disputes(as_frame(real), expectations, statuses)
    assert conclusion.ratio.text() == "15/15 (100.0%)" and conclusion.passed, conclusion.cases
    assert status.passed
    counts = pd.Series([d.conclusion.value for d in real.values()]).value_counts().to_dict()
    assert counts == {"CORRECTION_REQUIRED": 8, "NO_BILLING_ERROR": 6, "OVERPAYMENT_REFUND": 1}
    assert real["DSP00015"].dispute_type == "AMOUNT_HIGH" and real["DSP00015"].reason_code == "USAGE_ERROR"


# ---------------------------------------------------------------- 이의제기 채점


def test_score_disputes_counts_mismatches():
    exp = pd.DataFrame([
        {"dispute_id": "D1", "invoice_id": "I1", "expected_conclusion": "CORRECTION_REQUIRED",
         "expected_reason_code": "RATE_ERROR", "expected_correction_amount": -100, "expected_refund_amount": 0},
        {"dispute_id": "D2", "invoice_id": "I2", "expected_conclusion": "NO_BILLING_ERROR",
         "expected_reason_code": "", "expected_correction_amount": 0, "expected_refund_amount": 0},
        {"dispute_id": "D3", "invoice_id": "I3", "expected_conclusion": "OVERPAYMENT_REFUND",
         "expected_reason_code": "", "expected_correction_amount": 0, "expected_refund_amount": 50},
    ]).set_index("dispute_id")
    diag = pd.DataFrame([
        {"dispute_id": "D1", "invoice_id": "I1", "conclusion": "CORRECTION_REQUIRED", "reason_code": "RATE_ERROR",
         "correction_amount": -99, "refund_amount": 0},  # 금액 1원 차이 → 불일치
        {"dispute_id": "D2", "invoice_id": "I2", "conclusion": "NO_BILLING_ERROR", "reason_code": "",
         "correction_amount": 0, "refund_amount": 0},
    ]).set_index("dispute_id")  # D3 진단 없음 → 불일치
    statuses = {"D1": ("I1", "RESOLVED_NO_ERROR"), "D2": ("I2", "RESOLVED_NO_ERROR"), "D3": ("I3", "IN_REVIEW")}
    conclusion, status = score_disputes(diag, exp, statuses)
    assert (conclusion.ratio.num, conclusion.ratio.den, conclusion.cases) == (1, 3, ["D1", "D3"])
    assert (status.ratio.num, status.cases) == (1, ["D1", "D3"])  # 정정 필요인데 정상 종결 / 정상인데 미종결
    assert not conclusion.passed and not status.passed
