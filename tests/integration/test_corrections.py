"""S10 통합 테스트 — 테스트 DB에서 정정 요청·승인·반려, 이의제기 정정 후 종결, 원본 보존(T21), 명령·채점.

이 파일은 시작할 때 테스트 DB를 초기화하고 다시 적재한다 (다른 통합 테스트 파일과 독립).
"""

import hashlib
import importlib.util
import shutil
from datetime import date, datetime

import pytest

from billing_check.config import PROJECT_ROOT
from billing_check.corrections import service as corrections
from billing_check.corrections.service import CorrectionError
from billing_check.db.loader import export_table_csv, integrity_on_db, load_app_data_into_db, reset_schema
from billing_check.detection.runner import data_from_db, run_and_save
from billing_check.disputes import service as disputes
from billing_check.generator.quality import load_ground_truth, run_quality_checks
from billing_check.history import recorder

AS_OF = date(2026, 11, 20)
REQ, APP, RES = datetime(2026, 11, 20, 10, 30), datetime(2026, 11, 20, 15), datetime(2026, 11, 20, 16)
DSP, INV = "DSP00011", "INV-202609-00077"  # 요율 오류 이의제기 (정정 −209,656원)
OTHER = "INV-202608-00077"  # 이의제기 없는 요율 오류 (−229,559원)
ORIGINAL = ("invoices", "invoice_lines", "payments")


def script(name):
    spec = importlib.util.spec_from_file_location(name, PROJECT_ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.main


def prepare(conn, saved_output, tmp):
    """적재 → 탐지 → 이의제기 처리(S9)까지 마친 상태."""
    reset_schema(conn)
    load_app_data_into_db(conn, saved_output / "app_data")
    run_and_save(conn, AS_OF)
    assert script("process_disputes")(["--target", "test", "--output", str(tmp)]) == 0


def detection(conn, invoice_id, rule):
    return conn.execute("SELECT detection_id FROM detection_results WHERE invoice_id = %s AND rule_code = %s "
                        "ORDER BY detection_id LIMIT 1", (invoice_id, rule)).fetchone()[0]


def any_detection(conn, rule):
    return conn.execute("SELECT invoice_id, detection_id FROM detection_results WHERE rule_code = %s "
                        "ORDER BY detection_id LIMIT 1", (rule,)).fetchone()


def count(conn, table):
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def hashes(conn):
    return {t: hashlib.sha256(export_table_csv(conn, t)).hexdigest() for t in ORIGINAL}


@pytest.fixture(scope="module")
def db(test_db, saved_output, tmp_path_factory):
    prepare(test_db, saved_output, tmp_path_factory.mktemp("s10"))
    return test_db


@pytest.fixture(scope="module")
def data(db):
    return data_from_db(db, AS_OF)


@pytest.fixture(scope="module")
def staff(db):
    return disputes.get(db, DSP)["assigned_staff_id"]


# ---------------------------------------------------------------- 요청


def test_request_refusals(db, data, staff):
    before = (count(db, "corrections"), count(db, "status_history"))
    r01 = detection(db, INV, "R01")
    r05_inv, r05 = any_detection(db, "R05")
    r07_inv, r07 = any_detection(db, "R07")
    cases = [
        ({"invoice_id": r05_inv, "detection_id": r05, "requested_by": staff}, "만들 수 없습니다"),  # 수납 규칙
        ({"invoice_id": r07_inv, "detection_id": r07, "requested_by": staff}, "만들 수 없습니다"),  # 경고
        ({"invoice_id": OTHER, "detection_id": r01, "requested_by": staff}, "의 것입니다"),  # 다른 청구서 탐지
        ({"invoice_id": INV, "detection_id": r01, "requested_by": "S04"}, "OPERATOR"),  # 승인 담당자가 요청
        ({"invoice_id": INV, "detection_id": "DET999999", "requested_by": staff}, "없습니다"),
        ({"invoice_id": INV, "detection_id": r01, "requested_by": staff, "dispute_id": "DSP00009"}, "의 것입니다"),
    ]
    for kw, msg in cases:
        with pytest.raises(CorrectionError, match=msg):
            corrections.request_correction(db, requested_at=REQ, data=data, **kw)
    with pytest.raises(CorrectionError, match="탐지 시각"):
        corrections.request_correction(db, INV, r01, staff, datetime(2026, 11, 1), data=data)
    assert (count(db, "corrections"), count(db, "status_history")) == before


def test_request_approve_and_close_dispute(db, data, staff):
    r01 = detection(db, INV, "R01")
    cid = corrections.request_correction(db, INV, r01, staff, REQ, data=data, dispute_id=DSP)
    c = corrections.get(db, cid)
    assert (cid, c["correction_status"], c["correction_amount"], c["reason_code"], c["settlement_method"]) == (
        "COR00001", "REQUESTED", -209_656, "RATE_ERROR", "NEXT_INVOICE_CREDIT")
    assert (c["before_total_amount"], c["after_total_amount"]) == (964_022, 754_366)
    assert c["before_supply_amount"] + c["before_vat_amount"] == c["before_total_amount"]
    with pytest.raises(CorrectionError, match="이미 요청 중"):
        corrections.request_correction(db, INV, r01, staff, REQ, data=data)
    with pytest.raises(disputes.DisputeError, match="승인된 정정이 없어"):
        disputes.resolve_with_correction(db, DSP, staff, RES)

    with pytest.raises(CorrectionError, match="APPROVER"):
        corrections.approve(db, cid, "S01", APP)
    with pytest.raises(CorrectionError, match="요청 시각"):
        corrections.approve(db, cid, "S04", datetime(2026, 11, 20, 10))
    with pytest.raises(CorrectionError, match="반려 사유"):
        corrections.reject(db, cid, "S04", APP, " ")
    corrections.approve(db, cid, "S04", APP)
    c = corrections.get(db, cid)
    assert (c["correction_status"], c["approved_by"], c["processed_at"]) == ("APPROVED", "S04", APP)
    assert db.execute("SELECT review_status FROM detection_results WHERE detection_id = %s", (r01,)).fetchone()[0] == "CONFIRMED"
    with pytest.raises(CorrectionError, match="요청 중인 정정만"):
        corrections.approve(db, cid, "S04", APP)
    with pytest.raises(CorrectionError, match="정정 금액이 0"):  # 이미 정정됨
        corrections.request_correction(db, INV, r01, staff, REQ, data=data)
    assert corrections.preview(db, INV, data).before.total == 754_366  # 원 청구서 + 승인된 정정

    other = "S01" if staff != "S01" else "S02"
    with pytest.raises(disputes.DisputeError, match="배정된 담당자"):
        disputes.resolve_with_correction(db, DSP, other, RES)
    with pytest.raises(disputes.DisputeError, match="정정 승인 시각"):
        disputes.resolve_with_correction(db, DSP, staff, datetime(2026, 11, 20, 14))
    assert disputes.resolve_with_correction(db, DSP, staff, RES) == cid
    d = disputes.get(db, DSP)
    assert d["dispute_status"] == "RESOLVED_CORRECTED" and "-209,656원" in d["resolution_summary"]
    assert "다음 청구에서 차감" in d["resolution_summary"]

    rows = db.execute("""SELECT entity_type, entity_id, from_status, to_status, changed_by FROM status_history
                         WHERE entity_id IN (%s, %s, %s) ORDER BY changed_at, history_id""", (cid, r01, DSP)).fetchall()
    assert rows[-4:] == [("CORRECTION", cid, None, "REQUESTED", staff),
                         ("CORRECTION", cid, "REQUESTED", "APPROVED", "S04"),
                         ("DETECTION", r01, "OPEN", "CONFIRMED", "S04"),
                         ("DISPUTE", DSP, "IN_REVIEW", "RESOLVED_CORRECTED", staff)]


def test_reject_then_request_again(db, data):
    r01 = detection(db, OTHER, "R01")
    cid = corrections.request_correction(db, OTHER, r01, "S02", REQ, data=data)
    corrections.reject(db, cid, "S04", APP, "근거 재확인 필요")
    c = corrections.get(db, cid)
    assert (c["correction_status"], c["approved_by"]) == ("REJECTED", "S04")
    note = db.execute("SELECT note FROM status_history WHERE entity_id = %s AND to_status = 'REJECTED'", (cid,)).fetchone()[0]
    assert "근거 재확인 필요" in note
    assert db.execute("SELECT review_status FROM detection_results WHERE detection_id = %s", (r01,)).fetchone()[0] == "OPEN"
    assert corrections.preview(db, OTHER, data).correction_amount == -229_559  # 반려된 정정은 반영되지 않음
    again = corrections.request_correction(db, OTHER, r01, "S03", REQ, data=data)
    assert again != cid and corrections.get(db, again)["correction_amount"] == -229_559


def test_approval_and_history_are_one_transaction(db, data, monkeypatch):
    inv = "INV-202610-00020"  # 할인 과다 (추가 청구 +21,251원)
    cid = corrections.request_correction(db, inv, detection(db, inv, "R04"), "S01", REQ, data=data)
    assert corrections.get(db, cid)["settlement_method"] == "ADDITIONAL_CHARGE"
    real = recorder.record

    def fail_on_detection(conn, entity_type, *a, **k):
        if entity_type == "DETECTION":
            raise RuntimeError("이력 저장 실패 (테스트)")
        return real(conn, entity_type, *a, **k)
    monkeypatch.setattr(recorder, "record", fail_on_detection)
    with pytest.raises(RuntimeError):
        corrections.approve(db, cid, "S04", APP)
    monkeypatch.undo()
    assert corrections.get(db, cid)["correction_status"] == "REQUESTED"
    assert db.execute("SELECT count(*) FROM status_history WHERE entity_id = %s", (cid,)).fetchone()[0] == 1
    assert db.execute("SELECT review_status FROM detection_results WHERE invoice_id = %s AND rule_code = 'R04'",
                      (inv,)).fetchone()[0] == "OPEN"


# ---------------------------------------------------------------- 명령 전체 흐름·원본 보존·채점


@pytest.fixture
def out(saved_output, tmp_path):
    folder = tmp_path / "output"
    shutil.copytree(saved_output / "ground_truth", folder / "ground_truth")
    return folder


def test_full_flow(test_db, saved_output, pipeline_data, out, capsys):
    db = test_db
    prepare(db, saved_output, out)
    originals = hashes(db)
    assert script("evaluate")(["--target", "test", "--output", str(out)]) == 0  # 정정 전: 정정 금액 '측정 안 함'
    capsys.readouterr()

    assert script("process_corrections")(["--target", "test", "--output", str(out), "--dry-run"]) == 0
    text = capsys.readouterr().out
    assert "정정 40건" in text and "하지 않음" in text and count(db, "corrections") == 0

    assert script("process_corrections")(["--target", "test", "--output", str(out)]) == 0
    text = capsys.readouterr().out
    assert "요청 40건 · 승인 40건 · 이의제기 정정 후 종결 8건" in text
    assert "RESOLVED_CORRECTED 8, RESOLVED_NO_ERROR 7" in text
    assert dict(db.execute("SELECT correction_status, count(*) FROM corrections GROUP BY 1").fetchall()) == {"APPROVED": 40}
    assert dict(db.execute("SELECT settlement_method, count(*) FROM corrections GROUP BY 1").fetchall()) == {
        "NEXT_INVOICE_CREDIT": 29, "REFUND": 1, "ADDITIONAL_CHARGE": 10}  # 환불 1건 = 해지 고객 C0089
    assert count(db, "status_history") == 37 + 40 + 40 + 40 + 8 == 165
    assert db.execute("SELECT count(*) FROM detection_results WHERE review_status = 'CONFIRMED'").fetchone()[0] == 40
    assert db.execute("SELECT count(*) FROM corrections WHERE dispute_id IS NOT NULL").fetchone()[0] == 8
    assert db.execute("SELECT count(*) FROM corrections c JOIN staff s ON s.staff_id = c.requested_by "
                      "WHERE s.role <> 'OPERATOR' OR c.approved_by = c.requested_by").fetchone()[0] == 0

    # 다시 실행해도 같은 결과
    assert script("process_corrections")(["--target", "test", "--output", str(out)]) == 0
    assert "요청 0건 · 승인 0건 · 이의제기 정정 후 종결 0건" in capsys.readouterr().out
    assert count(db, "status_history") == 165

    # 원본 보존 (T21)과 S4 검사 21개
    assert hashes(db) == originals
    loaded, results = integrity_on_db(db, pipeline_data.config)
    results += run_quality_checks(loaded, load_ground_truth(saved_output / "ground_truth"), pipeline_data.config)
    assert len(results) == 21 and all(r.passed for r in results), [(r.code, r.title) for r in results if not r.passed]

    # 채점
    assert script("evaluate")(["--target", "test", "--output", str(out)]) == 0
    md = next((out / "reports").glob("evaluation_RUN-*.md")).read_text(encoding="utf-8")
    assert "| 정정 금액 일치 (청구 오류 청구서, 승인된 정정 합 = 정상 금액 − 청구액) | 40/40 (100.0%) | 100% | ✅ |" in md
    assert "| 이의제기 처리 상태 (정상 → 정상 종결, 정정 필요 → 정정 후 종결) | 15/15 (100.0%) | 100% | ✅ |" in md
    assert "측정 안 함" not in md
    assert "| 감액 | 30 |" in (out / "reports" / "corrections.md").read_text(encoding="utf-8")
