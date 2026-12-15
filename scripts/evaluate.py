"""저장된 탐지 결과를 정답과 맞대어 채점한다 (S8).

사용법 (billing_check 폴더에서, 가상환경을 켜고 DB 컨테이너를 켠 뒤):
    python scripts/evaluate.py                          # 개발용 DB의 최신 실행을 채점
    python scripts/evaluate.py --run-id RUN-20261120-01 # 특정 실행을 채점

탐지 규칙을 다시 실행하지 않는다. 이의제기 결론은 scripts/process_disputes.py가 저장한
output/reports/dispute_diagnosis.csv를 채점한다(없으면 '측정 안 함'). 정정(corrections)이 있으면 정정 금액도 채점하고,
이때부터 정정 필요 이의제기는 '정정 후 종결'이어야 통과한다. DB와 데이터 파일은 바꾸지 않고 보고서 파일만 만든다.
결과: 화면에 표, output/reports/evaluation_<run_id>.md · .csv
종료 코드: 목표 모두 달성 0 / 목표 미달 있음 1 / 채점 불가(실행 결과·정답 없음, DB 접속 불가, 정답과 데이터 불일치) 2
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from billing_check.config import OUTPUT_DIR, load_generation_config
from billing_check.evaluation import report
from billing_check.evaluation.scorer import score, score_corrections, score_disputes
from billing_check.evaluation.source import (
    EvaluationInputError,
    check_consistency,
    latest_run_id,
    load_dispute_diagnosis,
    load_dispute_expectations,
    load_labels,
    read_corrections,
    read_detections,
    read_dispute_statuses,
    read_invoice_totals,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BILLING CHECK 탐지 엔진 채점")
    parser.add_argument("--target", choices=["dev", "test"], default="dev")
    parser.add_argument("--run-id", help="채점할 실행 번호 (기본: 최신)")
    parser.add_argument("--output", type=Path, default=OUTPUT_DIR, help="ground_truth를 읽고 reports에 쓸 output 폴더")
    args = parser.parse_args(argv)

    try:
        labels = load_labels(args.output / "ground_truth")
        expectations = load_dispute_expectations(args.output / "ground_truth")
        diagnosis = load_dispute_diagnosis(args.output / "reports")
        from billing_check.db.connection import connect, database_name, url_for

        source = f"DB {database_name(url_for(args.target))}"
        with connect(args.target) as conn:
            run_id = args.run_id or latest_run_id(conn)
            detections = read_detections(conn, run_id)
            check_consistency(labels, read_invoice_totals(conn))
            statuses = read_dispute_statuses(conn)
            corrections = read_corrections(conn)
        if set(expectations.index) != set(statuses):
            raise EvaluationInputError("정답과 DB의 이의제기 목록이 다릅니다")
        if diagnosis is not None and not set(diagnosis.index) <= set(statuses):
            raise EvaluationInputError("진단 결과에 DB에 없는 이의제기가 있습니다. scripts/process_disputes.py를 다시 실행하세요.")
    except EvaluationInputError as exc:
        print(f"[중단] {exc}")
        return 2
    except Exception as exc:  # noqa: BLE001 — DB 접속 실패 등은 '채점 불가'로 알린다
        print(f"[중단] 채점할 수 없습니다: {type(exc).__name__}: {exc}")
        return 2

    evaluation = score(detections, labels)
    corrected = len(corrections) > 0
    if diagnosis is not None:
        evaluation.dispute_metrics = score_disputes(diagnosis, expectations, statuses, require_corrected=corrected)
    if corrected:
        evaluation.correction_metrics = score_corrections(corrections, labels)
    print(report.console_table(evaluation, run_id))
    folder = args.output / "reports"
    folder.mkdir(parents=True, exist_ok=True)
    md = folder / f"evaluation_{run_id}.md"
    md.write_text(report.markdown(evaluation, run_id=run_id, source=source, as_of=load_generation_config().as_of_date),
                  encoding="utf-8", newline="\n")
    (folder / f"evaluation_{run_id}.csv").write_text(report.csv_text(evaluation, run_id), encoding="utf-8", newline="\n")
    print(f"[보고서] {md} (.csv 함께)")
    return 0 if evaluation.passed else 1


if __name__ == "__main__":
    sys.exit(main())
