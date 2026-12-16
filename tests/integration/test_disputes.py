"""S9 통합 테스트 — 테스트 DB에서 이의제기 상태 처리·이력·명령·채점을 확인한다.

이 파일은 시작할 때 테스트 DB를 초기화하고 다시 적재한다 (다른 통합 테스트 파일과 독립).
"""

import importlib.util
import shutil
from datetime import date, datetime

import pytest

from billing_check.codes import DisputeStatus, EntityType
from billing_check.config import PROJECT_ROOT
from billing_check.db.loader import (
    export_table_csv,
    integrity_on_db,
    load_app_data_into_db,
    reset_schema,
    table_counts,
)
from billing_check.detection.runner import run_and_save
from billing_check.disputes import service
from billing_check.disputes.diagnosis import DiagnosisContext, DiagnosisError
from billing_check.generator.quality import load_ground_truth, run_quality_checks
from billing_check.history import recorder
from billing_check.history.recorder import HistoryError

AS_OF = date(2026, 11, 20)
REVIEW, RESOLVE = datetime(2026, 11, 20, 10), datetime(2026, 11, 20, 11)
NORMAL, CORRECTION = "DSP00009", "DSP00011"  # 정상 청구 / 요율 오류 (정정 필요)
UNCHANGED = ("contracts", "plan_rates", "usage_records", "invoices", "invoice_lines", "payments",
             "detection_results", "corrections", "staff", "customers", "plans")


def script(name):
    spec = importlib.util.spec_from_file_location(name, PROJECT_ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.main


def reload(conn, saved_output, *, detect=True):
    reset_schema(conn)
    load_app_data_into_db(conn, saved_output / "app_data")
    if detect:
        run_and_save(conn, AS_OF)


def history(conn, dispute_id):
    return conn.execute("""SELECT from_status, to_status, changed_by, changed_at FROM status_history
                           WHERE entity_id = %s ORDER BY changed_at, history_id""", (dispute_id,)).fetchall()


def status(conn, dispute_id):
    return service.get(conn, dispute_id)["dispute_status"]


@pytest.fixture(scope="module")
def db(test_db, saved_output):
    reload(test_db, saved_output)
    return test_db


@pytest.fixture(scope="module")
def ctx(db):
    return DiagnosisContext.from_db(db, AS_OF)


# ---------------------------------------------------------------- 상태 처리와 이력


def test_review_requires_operator_and_order(db):
    n = len(history(db, NORMAL))
    with pytest.raises(service.DisputeError, match="OPERATOR"):
        service.start_review(db, NORMAL, "S04", REVIEW)  # 승인 담당자
    with pytest.raises(service.DisputeError, match="허용되지 않습니다"):
        service.resolve_no_error(db, NORMAL, "S01", RESOLVE, "요약", as_of_date=AS_OF)  # 접수 → 바로 종결
    with pytest.raises(service.DisputeError, match="접수 시각"):
        service.start_review(db, NORMAL, "S01", datetime(2026, 1, 1))
    assert status(db, NORMAL) == DisputeStatus.RECEIVED and len(history(db, NORMAL)) == n


def test_review_then_resolve_normal(db, ctx):
    service.start_review(db, NORMAL, "S01", REVIEW)
    d = service.get(db, NORMAL)
    assert (d["dispute_status"], d["assigned_staff_id"]) == ("IN_REVIEW", "S01")
    with pytest.raises(service.DisputeError, match="허용되지 않습니다"):
        service.start_review(db, NORMAL, "S02", REVIEW)  # 두 번 검토 시작
    with pytest.raises(service.DisputeError, match="배정된 담당자"):
        service.resolve_no_error(db, NORMAL, "S02", RESOLVE, "요약", as_of_date=AS_OF, context=ctx)
    with pytest.raises(service.DisputeError, match="요약"):
        service.resolve_no_error(db, NORMAL, "S01", RESOLVE, "  ", as_of_date=AS_OF, context=ctx)
    service.resolve_no_error(db, NORMAL, "S01", RESOLVE, "청구 정상 안내", as_of_date=AS_OF, context=ctx)
    d = service.get(db, NORMAL)
    assert (d["dispute_status"], d["resolved_at"], d["resolution_summary"]) == ("RESOLVED_NO_ERROR", RESOLVE, "청구 정상 안내")
    assert [h[:3] for h in history(db, NORMAL)] == [
        (None, "RECEIVED", "SYSTEM"), ("RECEIVED", "IN_REVIEW", "S01"), ("IN_REVIEW", "RESOLVED_NO_ERROR", "S01")]
    with pytest.raises(service.DisputeError, match="허용되지 않습니다"):  # 종결 후 변경
        service.resolve_no_error(db, NORMAL, "S01", RESOLVE, "다시", as_of_date=AS_OF, context=ctx)


def test_correction_required_cannot_be_resolved_as_normal(db, ctx):
    service.start_review(db, CORRECTION, "S02", REVIEW)
    with pytest.raises(service.DisputeError, match="정상 종결할 수 없습니다"):
        service.resolve_no_error(db, CORRECTION, "S02", RESOLVE, "정상입니다", as_of_date=AS_OF, context=ctx)
    assert status(db, CORRECTION) == "IN_REVIEW" and len(history(db, CORRECTION)) == 2


def test_status_and_history_are_one_transaction(db, monkeypatch):
    """이력 기록이 실패하면 상태 변경도 저장되지 않는다."""
    def broken(*_a, **_k):
        raise RuntimeError("이력 저장 실패 (테스트)")
    monkeypatch.setattr(recorder, "record", broken)
    with pytest.raises(RuntimeError):
        service.start_review(db, "DSP00012", "S03", REVIEW)
    monkeypatch.undo()
    d = service.get(db, "DSP00012")
    assert (d["dispute_status"], d["assigned_staff_id"]) == ("RECEIVED", None) and len(history(db, "DSP00012")) == 1


def test_recorder_rejects_bad_history(db):
    n = db.execute("SELECT count(*) FROM status_history").fetchone()[0]
    with pytest.raises(HistoryError, match="허용되지 않습니다"):
        recorder.record(db, EntityType.DISPUTE, "DSP00015", DisputeStatus.RECEIVED, DisputeStatus.RESOLVED_NO_ERROR,
                        "S01", REVIEW)
    with pytest.raises(HistoryError, match="마지막 이력 상태"):
        recorder.record(db, EntityType.DISPUTE, "DSP00015", DisputeStatus.IN_REVIEW, DisputeStatus.RESOLVED_NO_ERROR,
                        "S01", REVIEW)
    with pytest.raises(HistoryError, match="빠릅니다"):
        recorder.record(db, EntityType.DISPUTE, "DSP00015", DisputeStatus.RECEIVED, DisputeStatus.IN_REVIEW,
                        "S01", datetime(2026, 11, 1))
    assert db.execute("SELECT count(*) FROM status_history").fetchone()[0] == n
    assert not hasattr(recorder, "update") and not hasattr(recorder, "delete")


def test_receive_new_dispute(db):
    new = service.receive(db, invoice_id="INV-202610-00020", received_at=datetime(2026, 11, 19, 9, 30),
                          channel="EMAIL", dispute_type="OTHER", customer_request="청구 내역 확인 부탁드립니다.")
    assert new == "DSP00016" and status(db, new) == "RECEIVED"
    assert [h[:3] for h in history(db, new)] == [(None, "RECEIVED", "SYSTEM")]


# ---------------------------------------------------------------- 명령 전체 흐름과 채점


@pytest.fixture
def out(saved_output, tmp_path):
    folder = tmp_path / "output"
    shutil.copytree(saved_output / "ground_truth", folder / "ground_truth")
    return folder


def test_no_detection_run_stops(test_db, saved_output, out, capsys):
    reload(test_db, saved_output, detect=False)
    with pytest.raises(DiagnosisError):
        DiagnosisContext.from_db(test_db, AS_OF)
    assert script("process_disputes")(["--target", "test", "--output", str(out)]) == 2
    assert "탐지 결과가 없습니다" in capsys.readouterr().out


def test_full_flow_and_score(test_db, saved_output, pipeline_data, out, capsys):
    reload(test_db, saved_output)
    db = test_db
    before = {t: export_table_csv(db, t) for t in UNCHANGED}

    # 진단만: DB를 바꾸지 않고, 채점 전에는 '측정 안 함'
    assert script("process_disputes")(["--target", "test", "--output", str(out), "--dry-run"]) == 0
    assert db.execute("SELECT count(*) FROM status_history").fetchone()[0] == 15
    assert script("evaluate")(["--target", "test", "--output", str(out)]) == 1  # 진단만 했으므로 처리 상태 미달

    assert script("process_disputes")(["--target", "test", "--output", str(out)]) == 0
    text = capsys.readouterr().out
    assert "상태 변경 22건" in text and "IN_REVIEW 8, RESOLVED_NO_ERROR 7" in text
    rows = db.execute("SELECT dispute_status, count(*) FROM disputes GROUP BY 1").fetchall()
    assert dict(rows) == {"IN_REVIEW": 8, "RESOLVED_NO_ERROR": 7}
    assert db.execute("SELECT count(*) FROM status_history").fetchone()[0] == 37
    assert dict(db.execute("SELECT assigned_staff_id, count(*) FROM disputes GROUP BY 1").fetchall()) == {
        "S01": 5, "S02": 5, "S03": 5}

    # 다시 실행해도 같은 결과
    assert script("process_disputes")(["--target", "test", "--output", str(out)]) == 0
    assert "상태 변경 0건" in capsys.readouterr().out
    assert db.execute("SELECT count(*) FROM status_history").fetchone()[0] == 37

    # 청구서·결제·탐지 결과 등은 바뀌지 않고, S4 검사(T12 기준일 이후 일시 포함)를 모두 통과
    assert {t: export_table_csv(db, t) for t in UNCHANGED} == before
    loaded, results = integrity_on_db(db, pipeline_data.config)
    results += run_quality_checks(loaded, load_ground_truth(saved_output / "ground_truth"), pipeline_data.config)
    assert len(results) == 21 and all(r.passed for r in results), [(r.code, r.title) for r in results if not r.passed]

    # 채점: 이의제기 결론 15/15, 처리 상태 15/15
    assert script("evaluate")(["--target", "test", "--output", str(out)]) == 0
    md = next((out / "reports").glob("evaluation_RUN-*.md")).read_text(encoding="utf-8")
    assert "| 이의제기 결론 일치 (결론·사유·정정 금액·환불 금액) | 15/15 (100.0%) | 100% | ✅ |" in md
    assert "이의제기 결론 일치: 측정 안 함" not in md and "정정 금액 일치: 측정 안 함" in md  # 정정은 S10
    report = (out / "reports" / "dispute_diagnosis.md").read_text(encoding="utf-8")
    assert "| 정정 필요 | 8 |" in report and "DSP00003" in report
    assert table_counts(db)["status_history"] == 37
