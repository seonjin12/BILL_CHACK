"""S12 통합 테스트 — 처음부터 끝까지 한 번에 (결정 E1~E8).

실제 명령 스크립트를 README 순서 그대로 **별도 프로세스로** 실행한다:
  생성 → 검증 → 적재 → 대사 → 탐지 → 채점 → 이의제기 처리 → (페르소나 단계) → 정정 처리 → 채점
그 뒤 계획서 5.2의 통합 테스트 항목을 한꺼번에 확인한다.

흐름은 docs/personas.md 순서를 따른다.
  시스템이 오류를 찾는다 → 처리 담당자가 이의제기를 진단·정정 요청한다 → 김민준(S01)은 자기 요청을 승인할 수 없다
  → 최유진(S04)이 승인한다 → 처리 담당자가 이의제기를 종결한다 → 고객사는 계산 근거가 담긴 안내를 받는다

- 생성 결과는 임시 폴더, DB는 테스트 DB만 쓴다. 승인된 output/과 개발 DB는 건드리지 않는다 (E2).
- 시작할 때 테스트 DB를 초기화한다(load_db --reset). 다른 통합 테스트 파일과 데이터를 공유하지 않는다.
"""

import csv
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, time
from pathlib import Path

import pytest

from billing_check.config import OUTPUT_DIR, PROJECT_ROOT, load_generation_config
from billing_check.corrections import service as corrections
from billing_check.corrections.service import CorrectionError
from billing_check.db.loader import export_table_csv, integrity_on_db
from billing_check.fingerprint import file_sha256
from billing_check.generator.quality import load_ground_truth, run_quality_checks
from billing_check.generator.writer import APPROVED_FINGERPRINTS_PATH, output_files

UTF8_ENV = {**os.environ, "PYTHONIOENCODING": "utf-8"}
CONFIG = load_generation_config()
AS_OF = CONFIG.as_of_date
ORIGINAL = ("invoices", "invoice_lines", "payments")
WORKFLOW = ("disputes", "corrections", "status_history", "detection_results")
RUN_FILE = "generation_run.json"  # 실행 시각이 들어가는 유일한 파일 — 재현성 비교에서 뺀다 (설계 결정 G1)

# 페르소나 (docs/personas.md)
MINJUN, YUJIN = "S01", "S04"
MINJUN_DISPUTE, MINJUN_INVOICE = "DSP00010", "INV-202609-00064"  # 김민준에게 배정되는 사용량 오류 이의제기 (−181,288원)
CUSTOMER_DISPUTE = "DSP00011"  # 주식회사 해든미디어 — 요율 인하 미반영 (−209,656원)
REQUEST_AT, APPROVE_AT = datetime.combine(AS_OF, time(10, 30)), datetime.combine(AS_OF, time(15, 0))


def run(name: str, *args: str) -> str:
    """scripts/<name>.py를 별도 프로세스로 실행한다. 종료 코드 0이 아니면 출력과 함께 실패."""
    done = subprocess.run([sys.executable, str(PROJECT_ROOT / "scripts" / f"{name}.py"), *args],
                          capture_output=True, text=True, encoding="utf-8", env=UTF8_ENV, cwd=PROJECT_ROOT, check=False)
    assert done.returncode == 0, f"{name} {' '.join(args)} → 종료 코드 {done.returncode}\n{done.stdout}\n{done.stderr}"
    return done.stdout


def files(folder: Path) -> dict[str, str]:
    return {p.relative_to(folder).as_posix(): file_sha256(p) for p in folder.rglob("*")
            if p.is_file() and p.name != RUN_FILE and "reports" not in p.relative_to(folder).parts}


def table_hashes(conn, tables) -> dict[str, str]:
    return {t: hashlib.sha256(export_table_csv(conn, t)).hexdigest() for t in tables}


def metrics(out: Path, run_id: str) -> dict[tuple[str, str], tuple[int, int, bool]]:
    rows = csv.DictReader((out / "reports" / f"evaluation_{run_id}.csv").read_text(encoding="utf-8").splitlines())
    return {(r["metric"], r["rule"]): (int(r["numerator"]), int(r["denominator"]), r["passed"] == "True") for r in rows}


def latest_run(conn) -> str:
    return conn.execute("SELECT max(run_id) FROM detection_results").fetchone()[0]


# ---------------------------------------------------------------- 전체 흐름 (모듈에서 한 번)


@pytest.fixture(scope="module")
def flow(test_db, tmp_path_factory):
    """명령을 사용 순서대로 실행하고, 중간 상태를 기록해 둔다."""
    out = tmp_path_factory.mktemp("e2e") / "output"
    conn = test_db
    log: dict = {"out": out}

    # 1. 시스템 — 데이터 준비
    run("generate_data", "--output", str(out))
    run("validate_data", "--output", str(out))
    run("load_db", "--target", "test", "--output", str(out), "--reset")
    run("reconcile", "--source", "db", "--target", "test", "--output", str(out))
    log["original_before"] = table_hashes(conn, ORIGINAL)

    # 2. 시스템 — 오류 탐지와 채점
    run("run_detection", "--target", "test", "--output", str(out))
    run_id = latest_run(conn)
    log["run_id"] = run_id
    run("evaluate", "--target", "test", "--output", str(out))
    log["detection_metrics"] = metrics(out, run_id)

    # 3. 처리 담당자 — 이의제기 검토·진단 (정상 건은 안내 후 종결)
    run("process_disputes", "--target", "test", "--output", str(out))

    # 4. 김민준 — 배정된 이의제기의 정정을 요청하고, 자기 요청을 승인하려다 거부된다
    det = conn.execute("SELECT detection_id FROM detection_results WHERE run_id = %s AND invoice_id = %s "
                       "AND rule_code IN ('R01','R02','R03','R04') AND severity = 'ERROR' ORDER BY rule_code, detection_id LIMIT 1",
                       (run_id, MINJUN_INVOICE)).fetchone()[0]
    log["minjun_correction"] = corrections.request_correction(conn, MINJUN_INVOICE, det, MINJUN, REQUEST_AT,
                                                              as_of_date=AS_OF, dispute_id=MINJUN_DISPUTE)
    before = table_hashes(conn, WORKFLOW)
    with pytest.raises(CorrectionError) as refused:
        corrections.approve(conn, log["minjun_correction"], MINJUN, APPROVE_AT)
    log["minjun_refusal"] = str(refused.value)
    log["unchanged_after_refusal"] = table_hashes(conn, WORKFLOW) == before

    # 5. 최유진 — 정정 승인 / 처리 담당자 — 정정 후 종결 (일괄 처리 명령)
    run("process_corrections", "--target", "test", "--output", str(out))
    run("evaluate", "--target", "test", "--output", str(out))
    log["final_metrics"] = metrics(out, run_id)
    log["original_after"] = table_hashes(conn, ORIGINAL)

    # 6. 같은 명령을 한 번 더 — 아무것도 바뀌지 않아야 한다 (E5)
    workflow_before = table_hashes(conn, WORKFLOW)
    run("process_disputes", "--target", "test", "--output", str(out))
    run("process_corrections", "--target", "test", "--output", str(out))
    log["rerun_unchanged"] = table_hashes(conn, WORKFLOW) == workflow_before
    return log


@pytest.fixture(scope="module")
def db(flow, test_db):
    return test_db


# ---------------------------------------------------------------- 1. 데이터 준비


def test_generated_files_match_approved_fingerprints(flow, pipeline_data, saved_output):
    """같은 시드 → 저장된 파일의 해시 = 승인된 지문 (E3, T19). output/이 없는 새 컴퓨터에서도 확인할 수 있다."""
    approved = json.loads(APPROVED_FINGERPRINTS_PATH.read_text(encoding="utf-8"))["tables"]
    tracked = [f for f in output_files(pipeline_data) if f.approved_key]
    assert len(tracked) >= 11
    assert {f.path: file_sha256(flow["out"] / f.path) for f in tracked} == {f.path: approved[f.approved_key] for f in tracked}
    assert files(flow["out"]) == files(saved_output)  # 지문이 없는 파일(빈 표·메타)까지: 다른 프로세스에서 만들어도 같다


@pytest.mark.skipif(not OUTPUT_DIR.exists(), reason="output/이 없습니다 (scripts/generate_data.py로 만든 뒤 비교)")
def test_generated_data_matches_project_output(flow):
    """프로젝트 output/도 새로 만든 파일과 바이트까지 같다."""
    assert files(flow["out"]) == files(OUTPUT_DIR)


def test_no_ground_truth_in_app_db(db):
    """앱 DB에는 정답 표가 없다 (T22)."""
    names = [r[0] for r in db.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'")]
    assert names and not [n for n in names if n.startswith("gt_")]


def test_integrity_and_quality_checks_pass_on_db(flow, db):
    """흐름을 모두 마친 DB에서도 S4 검사 21개가 모두 통과한다."""
    loaded, results = integrity_on_db(db, CONFIG)
    results += run_quality_checks(loaded, load_ground_truth(flow["out"] / "ground_truth"), CONFIG)
    assert len(results) == 21
    assert [r.code for r in results if not r.passed] == []


# ---------------------------------------------------------------- 2. 시스템 — 오류 탐지


def test_detection_is_exact(flow):
    """R01~R06 재현율·정밀도·금액 100%, 정상 청구서 1,172건 오탐 0건 (계획서 6.5)."""
    m = flow["detection_metrics"]
    expected = {"R01": 8, "R02": 12, "R03": 10, "R04": 10, "R05": 16, "R06": 12}
    for rule, n in expected.items():
        for metric in ("recall", "precision", "amount_accuracy"):
            assert m[(metric, rule)] == (n, n, True), (metric, rule)
    assert m[("normal_false_positive", "")] == (0, 1172, True)
    assert m[("r07_normal_rate", "")] == (0, 1172, True)
    assert m[("billing_amount", "")] == (40, 40, True)
    assert m[("payment_amount", "")] == (28, 28, True)


# ---------------------------------------------------------------- 3~5. 페르소나 — 처리·승인·종결


def test_minjun_cannot_approve_own_request(flow):
    """김민준(처리 담당)은 정정을 승인할 수 없고, 거부되면 데이터는 그대로다 (직무 분리)."""
    assert "APPROVER" in flow["minjun_refusal"]
    assert flow["unchanged_after_refusal"]


def test_yujin_approved_minjuns_correction_and_minjun_closed_dispute(flow, db):
    c = corrections.get(db, flow["minjun_correction"])
    assert (c["invoice_id"], c["dispute_id"], c["correction_amount"]) == (MINJUN_INVOICE, MINJUN_DISPUTE, -181_288)
    assert (c["correction_status"], c["requested_by"], c["approved_by"]) == ("APPROVED", MINJUN, YUJIN)
    d = db.execute("SELECT dispute_status, assigned_staff_id FROM disputes WHERE dispute_id = %s", (MINJUN_DISPUTE,)).fetchone()
    assert d == ("RESOLVED_CORRECTED", MINJUN)


def test_customer_receives_calculation_basis(db):
    """주식회사 해든미디어는 적용됐어야 할 요율·다시 계산한 금액·정정 금액이 담긴 안내를 받는다."""
    status, summary = db.execute("SELECT dispute_status, resolution_summary FROM disputes WHERE dispute_id = %s",
                                 (CUSTOMER_DISPUTE,)).fetchone()
    assert status == "RESOLVED_CORRECTED"
    assert "-209,656원" in summary and "다음 청구에서 차감" in summary
    name = db.execute("SELECT c.customer_name FROM disputes d JOIN invoices i USING (invoice_id) "
                      "JOIN contracts ct USING (contract_id) JOIN customers c USING (customer_id) "
                      "WHERE d.dispute_id = %s", (CUSTOMER_DISPUTE,)).fetchone()[0]
    assert name == "주식회사 해든미디어"


def test_dispute_and_correction_scores(flow):
    m = flow["final_metrics"]
    assert m[("dispute_conclusion", "")] == (15, 15, True)
    assert m[("dispute_status", "")] == (15, 15, True)
    assert m[("correction_amount", "")] == (40, 40, True)
    assert m[("unexpected_correction", "")] == (0, 1210, True)
    assert all(passed for *_, passed in m.values())


# ---------------------------------------------------------------- 원본 보존 · 처리 이력 · 재실행


def test_original_tables_unchanged(flow):
    """탐지·이의제기·정정을 모두 거쳐도 청구서·청구 상세·결제는 그대로다 (T21)."""
    assert flow["original_after"] == flow["original_before"]


def test_every_status_change_has_one_history_row(db):
    """상태 변경 횟수 = 이력 행 수: 이의제기 15건 × (접수·검토·종결) + 정정 × (요청·승인) + 확정된 탐지."""
    n_corr = db.execute("SELECT count(*) FROM corrections").fetchone()[0]
    n_confirmed = db.execute("SELECT count(*) FROM detection_results WHERE review_status = 'CONFIRMED'").fetchone()[0]
    assert (n_corr, n_confirmed) == (40, 40)
    assert db.execute("SELECT count(*) FROM status_history").fetchone()[0] == 15 * 3 + n_corr * 2 + n_confirmed

    # 이력 사슬: 각 대상의 이력은 앞 행의 '변경 후'에서 이어지고, 마지막 '변경 후'가 지금 상태다
    rows = db.execute("SELECT entity_type, entity_id, from_status, to_status, changed_at FROM status_history "
                      "ORDER BY entity_id, changed_at, history_id").fetchall()
    current = {**dict(db.execute("SELECT dispute_id, dispute_status FROM disputes").fetchall()),
               **dict(db.execute("SELECT correction_id, correction_status FROM corrections").fetchall()),
               **dict(db.execute("SELECT detection_id, review_status FROM detection_results").fetchall())}
    last: dict[str, tuple] = {}
    for _, eid, frm, to, at in rows:
        if eid in last:
            assert frm == last[eid][0] and at >= last[eid][1], eid
        last[eid] = (to, at)
        assert at.date() <= AS_OF  # 기준일 이후 시각 없음 (T12)
    assert all(current[eid] == to for eid, (to, _) in last.items())


def test_approver_differs_from_requester(db):
    rows = db.execute("SELECT c.requested_by, c.approved_by, r.role, a.role FROM corrections c "
                      "JOIN staff r ON r.staff_id = c.requested_by JOIN staff a ON a.staff_id = c.approved_by").fetchall()
    assert len(rows) == 40
    assert all(req != app and rr == "OPERATOR" and ar == "APPROVER" for req, app, rr, ar in rows)


def test_rerunning_commands_changes_nothing(flow):
    """처리 명령을 다시 실행해도 이의제기·정정·이력·탐지 상태가 두 번 바뀌지 않는다 (E5)."""
    assert flow["rerun_unchanged"]


# ---------------------------------------------------------------- 페르소나 문서 = 데이터


def test_persona_document_matches_staff_data(db):
    text = (PROJECT_ROOT / "docs" / "personas.md").read_text(encoding="utf-8")
    staff = dict(db.execute("SELECT staff_id, staff_name FROM staff").fetchall())
    roles = dict(db.execute("SELECT staff_id, role FROM staff").fetchall())
    table = re.findall(r"\*\*(\S+)\*\* \| (S0\d) \| (\w+)", text)  # 한눈에 표: | ... **이름** | ID | 역할 ...
    assert len(table) == 2
    for name, sid, role in table:
        assert (staff[sid], roles[sid]) == (name, role)
    for sid in ("S01", "S02", "S03", "S04"):
        assert staff[sid] in text  # 모든 직원 이름이 문서에 나온다
    assert (roles[MINJUN], roles[YUJIN]) == ("OPERATOR", "APPROVER")
