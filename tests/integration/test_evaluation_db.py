"""S8 통합 테스트 — 테스트 DB에 적재 → 탐지 저장 → scripts/evaluate.py 채점.

이 파일은 시작할 때 테스트 DB를 초기화하고 다시 적재한다 (다른 통합 테스트 파일과 독립).
"""

import shutil

import pytest

from billing_check.db.loader import load_app_data_into_db, reset_schema, table_counts
from billing_check.detection.runner import run_and_save


def evaluate_main(*args):
    import importlib.util

    from billing_check.config import PROJECT_ROOT

    spec = importlib.util.spec_from_file_location("evaluate_script", PROJECT_ROOT / "scripts" / "evaluate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.main(list(args))


@pytest.fixture(scope="module")
def db(test_db, saved_output):
    reset_schema(test_db)
    load_app_data_into_db(test_db, saved_output / "app_data")
    return test_db


@pytest.fixture
def out(saved_output, tmp_path):
    folder = tmp_path / "output"
    shutil.copytree(saved_output / "ground_truth", folder / "ground_truth")
    return folder


def test_no_run_yet_cannot_score(db, out, capsys):
    assert evaluate_main("--target", "test", "--output", str(out)) == 2
    assert "탐지 결과가 없습니다" in capsys.readouterr().out


def test_score_latest_run(db, out, pipeline_data, capsys):
    run_and_save(db, pipeline_data.config.as_of_date)
    run = run_and_save(db, pipeline_data.config.as_of_date)  # 최신 = -02
    before = table_counts(db)
    assert evaluate_main("--target", "test", "--output", str(out)) == 0
    text = capsys.readouterr().out
    assert f"[채점] {run.run_id}" in text and "목표 모두 달성" in text
    md = (out / "reports" / f"evaluation_{run.run_id}.md").read_text(encoding="utf-8")
    assert "| R01 | 요율 오류 | 8 | 8 | 8/8 (100.0%) | 8/8 (100.0%) | 8/8 (100.0%) | ✅ |" in md
    assert "0/1172 (0.0%)" in md and "40/40 (100.0%)" in md and "28/28 (100.0%)" in md and "테스트용 주입 6.24%" in md
    assert "없음 — 놓친 건, 잘못 찾은 건, 금액이 틀린 건이 하나도 없다" in md
    assert (out / "reports" / f"evaluation_{run.run_id}.csv").exists()
    assert table_counts(db) == before  # 채점은 DB를 바꾸지 않는다


def test_choose_run_and_unknown_run(db, out, capsys):
    assert evaluate_main("--target", "test", "--output", str(out), "--run-id", "RUN-20261120-01") == 0
    assert "[채점] RUN-20261120-01" in capsys.readouterr().out
    assert evaluate_main("--target", "test", "--output", str(out), "--run-id", "RUN-20990101-01") == 2


def test_ground_truth_from_other_data_is_refused(db, out, capsys):
    path = out / "ground_truth" / "gt_invoice_labels.csv"
    lines = path.read_text(encoding="utf-8").split("\n")
    cols = lines[1].split(",")
    cols[8] = str(int(cols[8]) + 1)  # billed_total_amount 1원 바꿈 = 다른 데이터에서 만든 정답
    lines[1] = ",".join(cols)
    path.write_text("\n".join(lines), encoding="utf-8")
    assert evaluate_main("--target", "test", "--output", str(out)) == 2
    assert "청구액이 다른 청구서가 1건" in capsys.readouterr().out


def test_wrong_detection_in_db_gives_exit_1(db, out, capsys):
    # DB에 엉뚱한 탐지 결과(정상 청구서에 ERROR)를 넣은 실행을 만들면 채점이 잡아낸다
    db.execute("""INSERT INTO detection_results VALUES ('DET999999', 'RUN-20261120-99', 'R04', 'INV-202605-00001', NULL,
                  'DISCOUNT_MISMATCH', 'ERROR', '15', '10', 1, '{}'::jsonb, TIMESTAMP '2026-11-20 09:00:00', 'OPEN')""")
    try:
        assert evaluate_main("--target", "test", "--output", str(out)) == 1
        text = capsys.readouterr().out
        assert "목표 미달 있음" in text and "1/1172" in text
        md = (out / "reports" / "evaluation_RUN-20261120-99.md").read_text(encoding="utf-8")
        assert "INV-202605-00001" in md
    finally:
        db.execute("DELETE FROM detection_results WHERE run_id = 'RUN-20261120-99'")
