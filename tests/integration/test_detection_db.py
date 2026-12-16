"""S7 통합 테스트 — 테스트용 DB에 탐지 결과를 저장하고 확인한다 (완료 기준 4).

이 파일은 시작할 때 테스트 DB를 초기화하고 다시 적재한다 (다른 통합 테스트 파일과 독립).
"""

from datetime import datetime

import pandas as pd
import psycopg
import pytest

from billing_check.codes import RuleCode
from billing_check.db import repository
from billing_check.db.loader import integrity_on_db, load_app_data_into_db, reset_schema, table_counts
from billing_check.detection.evidence import explain
from billing_check.detection.finding import Finding
from billing_check.detection.runner import run_and_save
from billing_check.generator.quality import load_ground_truth, run_quality_checks

PER_RULE = {"R01": 8, "R02": 12, "R03": 10, "R04": 10, "R05": 16, "R06": 12, "R07": 20}


@pytest.fixture(scope="module")
def db(test_db, saved_output):
    reset_schema(test_db)
    load_app_data_into_db(test_db, saved_output / "app_data")
    return test_db


@pytest.fixture(scope="module")
def runs(db, pipeline_data):
    before = table_counts(db)
    first = run_and_save(db, pipeline_data.config.as_of_date)
    second = run_and_save(db, pipeline_data.config.as_of_date)
    return before, first, second


def rows(conn, run_id):
    cur = conn.execute("SELECT * FROM detection_results WHERE run_id = %s ORDER BY detection_id", (run_id,))
    return pd.DataFrame(cur.fetchall(), columns=[c.name for c in cur.description])


def test_first_and_second_run_are_appended(db, runs):
    before, first, second = runs
    assert (first.run_id, second.run_id) == ("RUN-20261120-01", "RUN-20261120-02")
    assert (first.detection_ids[0], first.detection_ids[-1]) == ("DET000001", "DET000088")
    assert (second.detection_ids[0], second.detection_ids[-1]) == ("DET000089", "DET000176")
    assert repository.run_ids(db) == ["RUN-20261120-01", "RUN-20261120-02"]
    assert repository.run_summary(db, first.run_id) == PER_RULE == repository.run_summary(db, second.run_id)
    after = table_counts(db)
    assert after["detection_results"] == 176
    assert {k: v for k, v in after.items() if k != "detection_results"} == {
        k: v for k, v in before.items() if k != "detection_results"}  # 탐지는 다른 표를 바꾸지 않는다


def test_saved_rows(db, runs):
    _, first, _ = runs
    saved = rows(db, first.run_id)
    assert set(saved["detected_at"]) == {datetime(2026, 11, 20, 9, 0)}
    assert set(saved["review_status"]) == {"OPEN"}
    assert set(saved.loc[saved["rule_code"] == "R07", "severity"]) == {"WARNING"}
    assert set(saved.loc[saved["rule_code"] != "R07", "severity"]) == {"ERROR"}
    assert saved.loc[saved["rule_code"].isin(["R01", "R02"]), "line_id"].notna().all()
    assert saved.loc[saved["rule_code"].isin(["R04", "R05", "R06", "R07"]), "line_id"].isna().all()
    for r in saved.itertuples():  # 저장된 근거(JSONB)만으로 같은 설명 문장을 다시 만들 수 있다
        f = Finding(RuleCode(r.rule_code), r.invoice_id, int(r.impact_amount), r.evidence, r.line_id)
        assert explain(f) == r.evidence["explanation"]


def test_runs_have_same_content(db, runs):
    _, first, second = runs
    cols = ["rule_code", "invoice_id", "line_id", "finding_type", "severity", "expected_value", "actual_value",
            "impact_amount", "evidence"]
    pd.testing.assert_frame_equal(rows(db, first.run_id)[cols], rows(db, second.run_id)[cols])


def test_saved_amounts_match_ground_truth(db, runs, saved_output):
    # 정답은 이 테스트에서만 읽는다 (S8 채점 전의 확인)
    _, first, _ = runs
    labels = pd.read_csv(saved_output / "ground_truth" / "gt_invoice_labels.csv", dtype=str,
                         keep_default_na=False).set_index("invoice_id")
    saved = rows(db, first.run_id)
    for r in saved.itertuples():
        if r.rule_code in ("R01", "R02", "R03", "R04"):
            assert r.impact_amount == int(labels.loc[r.invoice_id, "billing_error_amount"])
        elif r.rule_code in ("R05", "R06"):
            assert r.impact_amount == int(labels.loc[r.invoice_id, "payment_error_amount"])
        else:
            assert r.impact_amount == 0


def test_s4_checks_still_pass_with_results(db, runs, saved_output, pipeline_data):
    loaded, integrity = integrity_on_db(db, pipeline_data.config)
    quality = run_quality_checks(loaded, load_ground_truth(saved_output / "ground_truth"), pipeline_data.config)
    results = integrity + quality
    assert all(r.passed for r in results), [(r.code, r.title) for r in results if not r.passed]


def test_failed_save_leaves_nothing(db, runs, pipeline_data):
    count = table_counts(db)["detection_results"]
    bad = [Finding(RuleCode.R04, "INV-202605-00001", 1), Finding(RuleCode.R04, "INV-NOT-EXIST", 1)]
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        repository.save_run(db, bad, as_of_date=pipeline_data.config.as_of_date,
                            detected_at=datetime(2026, 11, 20, 9, 0))
    assert table_counts(db)["detection_results"] == count  # 한 실행 = 한 트랜잭션
    assert repository.run_ids(db)[-1] == "RUN-20261120-02"
