"""청구서별 수납 상태를 판정하고 보고서를 만든다 (S6).

사용법 (billing_check 폴더에서, 가상환경을 켠 뒤):
    python scripts/reconcile.py                          # output/app_data 파일에서 읽기
    python scripts/reconcile.py --source db --target dev # 개발용 DB에서 읽기 (DB 컨테이너가 켜져 있어야 함)

입력은 청구서·결제·기준일뿐이다. 정답 데이터는 읽지 않는다.
결과: 화면에 상태별 건수, output/reports/reconciliation_report.md에 보고서 (DB·데이터 파일은 바꾸지 않음)
종료 코드: 성공 0 / 실행 불가(데이터 없음·형식 오류·DB 접속 불가) 2
"""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

import pandas as pd

from billing_check.config import OUTPUT_DIR, load_generation_config
from billing_check.reconciliation.payment_status import ReconciliationInputError, reconcile, state_counts
from billing_check.validation.loading import LoadedData, load_app_data, load_app_frames

LABELS = {"PAID": "완납", "PENDING": "납부 대기", "UNPAID": "미결제", "SHORT": "결제 부족", "OVER": "결제 초과"}


def _read(source: str, target: str, output: Path) -> tuple[LoadedData, str]:
    if source == "file":
        folder = output / "app_data"
        if not folder.exists():
            raise FileNotFoundError(f"{folder}이(가) 없습니다. 먼저 scripts/generate_data.py로 데이터를 만드세요.")
        return load_app_data(folder), f"파일 {folder}"
    from billing_check.db.connection import connect, database_name, url_for
    from billing_check.db.loader import export_app_frames

    with connect(target) as conn:
        return load_app_frames(export_app_frames(conn)), f"DB {database_name(url_for(target))}"


def _won(v) -> str:
    return f"{int(v):,}"


def render_report(result: pd.DataFrame, as_of: date, source: str) -> str:
    counts = state_counts(result)
    lines = [
        "# 정산·대사 결과", "",
        f"- 기준일: {as_of} · 입력: {source} · 청구서 {len(result):,}건",
        "- 수납액 = 성공(SUCCESS) 결제 합계, 대사 기준 = 원 청구서 합계(total_amount), 허용 오차 0원 (설계서 3.7)", "",
        "| 상태 | 건수 | 청구액 합계 | 수납액 합계 | 차액 합계 |", "|---|---:|---:|---:|---:|",
    ]
    for state, n in counts.items():
        part = result[result["payment_state"] == state]
        lines.append(f"| {LABELS[state]} ({state}) | {n:,} | {_won(part['billed_amount'].sum())} | "
                     f"{_won(part['paid_amount'].sum())} | {_won(part['difference'].sum())} |")
    issues = result[result["payment_state"].isin(["UNPAID", "SHORT", "OVER"])]
    lines += ["", f"## 확인이 필요한 청구서 ({len(issues)}건: 미결제·부족·초과)", ""]
    if len(issues):
        lines += ["| 청구서 | 상태 | 납부기한 | 청구액 | 수납액 | 차액 | 성공·실패 결제 | 연체일 |",
                  "|---|---|---|---:|---:|---:|---|---:|"]
        for r in issues.itertuples(index=False):
            overdue = "" if pd.isna(r.days_overdue) else f"{int(r.days_overdue)}일"
            lines.append(f"| {r.invoice_id} | {LABELS[r.payment_state]} | {r.due_date} | {_won(r.billed_amount)} | "
                         f"{_won(r.paid_amount)} | {_won(r.difference)} | {r.success_count}·{r.failed_count} | {overdue} |")
    else:
        lines.append("없음")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BILLING CHECK 정산·대사")
    parser.add_argument("--source", choices=["file", "db"], default="file")
    parser.add_argument("--target", choices=["dev", "test"], default="dev", help="--source db일 때 읽을 DB")
    parser.add_argument("--output", type=Path, default=OUTPUT_DIR)
    args = parser.parse_args(argv)

    as_of = load_generation_config().as_of_date
    try:
        data, source = _read(args.source, args.target, args.output)
    except Exception as exc:  # noqa: BLE001 — 파일 없음·DB 접속 실패를 모두 '실행 불가'로 알린다
        print(f"[중단] 데이터를 읽을 수 없습니다: {type(exc).__name__}: {exc}")
        return 2
    if len(data.format_violations):
        print(f"[중단] 입력 데이터 형식 오류 {len(data.format_violations)}건 — scripts/validate_data.py로 확인하세요.")
        return 2
    try:
        result = reconcile(data.tables["invoices"], data.tables["payments"], as_of)
    except ReconciliationInputError as exc:
        print(f"[중단] {exc}")
        return 2

    counts = state_counts(result)
    print(f"[대사] 기준일 {as_of} · {source} · 청구서 {len(result):,}건")
    print("       " + ", ".join(f"{LABELS[s]} {n:,}" for s, n in counts.items()))
    report = args.output / "reports" / "reconciliation_report.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(render_report(result, as_of, source), encoding="utf-8", newline="\n")
    print(f"[보고서] {report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
