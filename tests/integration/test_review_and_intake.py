"""탐지 '오류 아님' 처리와 새 이의제기 접수 — 정상 처리, 거부, 이력, 원본 보존.

이 파일은 시작할 때 테스트 DB를 초기화하고 다시 적재한다 (다른 통합 테스트 파일과 독립).
"""

import re
from datetime import date, datetime

import pytest

from billing_check.corrections import service as corrections
from billing_check.db.loader import export_table_csv, integrity_on_db, load_app_data_into_db, reset_schema
from billing_check.detection import review
from billing_check.detection.runner import data_from_db, run_and_save
from billing_check.disputes import service as disputes
from billing_check.disputes.diagnosis import DiagnosisContext, diagnose
from billing_check.history import recorder

AS_OF = date(2026, 11, 20)
AT = datetime(2026, 11, 20, 10)
R07_ONLY, R07_WITH_ERROR, R02 = "DET000075", "DET000086", "DET000013"
UNDISPUTED = "INV-202608-00077"  # 이의제기 없는 요율 오류 (−229,559원)
REQUEST = {"channel": "EMAIL", "dispute_type": "RATE_DOUBT", "customer_request": "요율을 확인해 주세요."}


@pytest.fixture(scope="module")
def db(test_db, saved_output):
    reset_schema(test_db)
    load_app_data_into_db(test_db, saved_output / "app_data")
    run_and_save(test_db, AS_OF)
    return test_db


@pytest.fixture(autouse=True)
def rollback(db):
    """테스트마다 되돌려 서로 영향을 주지 않게 한다."""
    db.execute("BEGIN")
    yield
    db.execute("ROLLBACK")


def status(conn, detection_id):
    return conn.execute("SELECT review_status FROM detection_results WHERE detection_id = %s", (detection_id,)).fetchone()[0]


def history_count(conn):
    return conn.execute("SELECT count(*) FROM status_history").fetchone()[0]


# ---------------------------------------------------------------- 탐지 '오류 아님'


def test_dismiss_records_reason_and_keeps_finding(db, pipeline_data):
    originals = {t: export_table_csv(db, t) for t in ("invoices", "invoice_lines", "payments")}
    columns = "impact_amount, evidence, severity, detected_at"
    before = db.execute(f"SELECT {columns} FROM detection_results WHERE detection_id = %s", (R07_ONLY,)).fetchone()
    review.dismiss(db, R07_ONLY, "S01", AT, "  고객 확인: 사용량 실제 증가 ")
    assert status(db, R07_ONLY) == "DISMISSED"
    assert db.execute("SELECT from_status, to_status, changed_by, changed_at, note FROM status_history WHERE entity_id = %s",
                      (R07_ONLY,)).fetchall() == [("OPEN", "DISMISSED", "S01", AT, "오류 아님: 고객 확인: 사용량 실제 증가")]
    assert db.execute(f"SELECT {columns} FROM detection_results WHERE detection_id = %s", (R07_ONLY,)).fetchone() == before
    assert {t: export_table_csv(db, t) for t in originals} == originals
    _, results = integrity_on_db(db, pipeline_data.config)
    assert [r.code for r in results if not r.passed] == []
    with pytest.raises(review.ReviewError, match="이미 검토가 끝난"):
        review.dismiss(db, R07_ONLY, "S01", AT, "다시")


@pytest.mark.parametrize(("detection_id", "staff_id", "at", "reason", "message"), [
    (R02, "S01", AT, "사유", "정정으로 처리"),  # 청구 오류는 닫을 수 없다
    (R07_WITH_ERROR, "S01", AT, "사유", "같은 청구서에 청구 오류"),
    (R07_ONLY, "S04", AT, "사유", "OPERATOR"),  # 승인 담당자
    (R07_ONLY, "S99", AT, "사유", "OPERATOR"),
    (R07_ONLY, "S01", AT, "  ", "사유가 필요"),
    (R07_ONLY, "S01", datetime(2026, 11, 1), "사유", "탐지 시각"),
    ("DET999999", "S01", AT, "사유", "없습니다"),
])
def test_dismiss_refusals_change_nothing(db, detection_id, staff_id, at, reason, message):
    n = history_count(db)
    with pytest.raises(review.ReviewError, match=message):
        review.dismiss(db, detection_id, staff_id, at, reason)
    assert history_count(db) == n
    assert db.execute("SELECT count(*) FROM detection_results WHERE review_status <> 'OPEN'").fetchone()[0] == 0


def test_all_billing_errors_are_blocked(db):
    ids = [r[0] for r in db.execute("SELECT detection_id FROM detection_results WHERE rule_code IN ('R01','R02','R03','R04')")]
    assert len(ids) == 40 and all(review.dismiss_block(db, i) for i in ids)


def test_pending_correction_blocks_dismiss(db):
    """수납 탐지도 같은 청구서의 정정이 승인 대기 중이면 닫지 않는다."""
    det, invoice_id = db.execute("SELECT detection_id, invoice_id FROM detection_results WHERE rule_code = 'R05' LIMIT 1").fetchone()
    assert review.dismiss_block(db, det) is None
    db.execute("""INSERT INTO corrections VALUES ('COR99999', %s, NULL, %s, 10, 1, 11, 0, 0, 0, -11, 'RATE_ERROR', 'x',
                  'REFUND', 'REQUESTED', 'S01', %s, NULL, NULL)""", (invoice_id, det, AT))
    assert "승인 대기" in review.dismiss_block(db, det)


def test_dismiss_is_one_transaction(db, monkeypatch):
    def broken(*_a, **_k):
        raise RuntimeError("이력 저장 실패 (테스트)")
    monkeypatch.setattr(recorder, "record", broken)
    with pytest.raises(RuntimeError):
        review.dismiss(db, R07_ONLY, "S01", AT, "사유")
    assert status(db, R07_ONLY) == "OPEN"


# ---------------------------------------------------------------- 새 이의제기 접수


def test_received_dispute_can_be_closed_with_correction(db, pipeline_data):
    """접수 → 진단 → 검토 → 정정 요청·승인 → 종결까지 이어진다."""
    did = disputes.receive(db, invoice_id=UNDISPUTED, received_at=AT, **REQUEST)
    d = diagnose(DiagnosisContext.from_db(db, AS_OF), did)
    assert (d.needs_correction, d.correction_amount) == (True, -229_559)
    disputes.start_review(db, did, "S01", AT)
    cid = corrections.request_correction(db, UNDISPUTED, d.detection_id, "S01", AT, data=data_from_db(db, AS_OF), dispute_id=did)
    corrections.approve(db, cid, "S04", AT)
    disputes.resolve_with_correction(db, did, "S01", AT)
    assert disputes.get(db, did)["dispute_status"] == "RESOLVED_CORRECTED"
    _, results = integrity_on_db(db, pipeline_data.config)
    assert [r.code for r in results if not r.passed] == []
    with pytest.raises(disputes.DisputeError, match="이미 정정"):  # 정정이 끝난 청구서
        disputes.receive(db, invoice_id=UNDISPUTED, received_at=AT, **REQUEST)


@pytest.mark.parametrize(("change", "message"), [
    ({"invoice_id": "INV-999999-99999"}, "없습니다"),
    ({"invoice_id": "INV-202609-00064"}, "DSP00010"),  # 미종결 이의제기가 있다
    ({"customer_request": "  "}, "요청 내용"),
    ({"customer_request": "가" * 1001}, "요청 내용"),
    ({"channel": "FAX"}, "접수 경로"),
    ({"dispute_type": "X"}, "유형"),
    ({"received_at": datetime(2026, 9, 5, 9)}, "청구일"),  # 청구일 당일 (T12 기준)
])
def test_receive_refusals_change_nothing(db, change, message):
    n = history_count(db)
    with pytest.raises(disputes.DisputeError, match=message):
        disputes.receive(db, **{"invoice_id": UNDISPUTED, "received_at": AT, **REQUEST, **change})
    assert history_count(db) == n and db.execute("SELECT count(*) FROM disputes").fetchone()[0] == 15


# ---------------------------------------------------------------- 안내 문장 계산식


def test_usage_within_allowance_is_worded_not_miscalculated(db):
    # 무료 제공량 안에서 쓴 청구서의 이의제기를 하나 접수해 확인한다 (STANDARD, 저장공간 36GB ≤ 50GB)
    within = disputes.receive(db, invoice_id="INV-202607-00009", received_at=AT, **REQUEST)
    ctx = DiagnosisContext.from_db(db, AS_OF)
    assert "저장공간 36GB, 무료 50GB 이내 = 0원" in diagnose(ctx, within).customer_message
    for did in ctx.disputes:
        for qty, free in re.findall(r"\(([\d,]+) − ([\d,]+)\) ×", diagnose(ctx, did).customer_message):
            assert int(qty.replace(",", "")) > int(free.replace(",", "")), did
