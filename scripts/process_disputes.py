"""이의제기를 진단하고 처리한다 (S9).

사용법 (billing_check 폴더에서, 가상환경을 켜고 DB 컨테이너를 켠 뒤, 탐지를 먼저 실행해 둔다):
    python scripts/process_disputes.py --dry-run   # 진단만 보기 (DB를 바꾸지 않음)
    python scripts/process_disputes.py             # 검토 시작 + '청구 정상' 건 종결

처리 (결정 F4·F7·F8):
  - RECEIVED → IN_REVIEW: 이의제기 번호 순서로 S01 → S02 → S03 배정, 기준일 10:00
  - 진단이 '정정 필요'가 아니면 → RESOLVED_NO_ERROR: 고객 안내 문장을 종결 요약으로, 기준일 11:00
  - '정정 필요'는 IN_REVIEW로 남긴다 (정정 승인 후 종결은 S10)
  - 이미 처리된 건은 건너뛴다 (다시 실행해도 같은 결과)
진단은 저장된 최신 탐지 결과 + 원천 재계산 + 결제 대사로 한다. 정답 데이터는 읽지 않는다.
결과: 화면, output/reports/dispute_diagnosis.md · .csv
종료 코드: 성공 0 / 실행 불가(DB 접속 불가·탐지 결과 없음·진단 불가) 2
"""

from __future__ import annotations

import argparse
import csv
import io
import sys
from datetime import datetime, time
from pathlib import Path

from billing_check.codes import DisputeStatus
from billing_check.config import OUTPUT_DIR, load_generation_config
from billing_check.disputes.diagnosis import Diagnosis, DiagnosisContext, DiagnosisError, diagnose

OPERATORS = ("S01", "S02", "S03")
REVIEW_TIME, RESOLVE_TIME = time(10, 0), time(11, 0)
CONCLUSION_NAMES = {"CORRECTION_REQUIRED": "정정 필요", "OVERPAYMENT_REFUND": "청구 정상 · 초과 수납 환불 안내",
                    "PAYMENT_FOLLOW_UP": "청구 정상 · 수납 안내", "NO_BILLING_ERROR": "청구 정상 · 근거 안내"}
CSV_COLUMNS = ["dispute_id", "invoice_id", "dispute_type", "run_id", "conclusion", "reason_code", "correction_amount",
               "refund_amount", "detection_id", "billed_total", "recalculated_total", "paid_amount", "payment_state",
               "dispute_status", "assigned_staff_id", "customer_message"]


def to_csv(rows: list[tuple[Diagnosis, dict]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(CSV_COLUMNS)
    for d, st in rows:
        w.writerow([d.dispute_id, d.invoice_id, d.dispute_type, d.run_id, d.conclusion.value, d.reason_code or "",
                    d.correction_amount, d.refund_amount, d.detection_id or "", d.billed_total, d.recalculated_total,
                    d.paid_amount, d.payment_state, st["dispute_status"], st["assigned_staff_id"] or "",
                    d.customer_message])
    return buf.getvalue()


def to_markdown(rows: list[tuple[Diagnosis, dict]], *, as_of, source: str, applied: bool) -> str:
    counts: dict[str, int] = {}
    for d, _ in rows:
        counts[d.conclusion.value] = counts.get(d.conclusion.value, 0) + 1
    lines = ["# 이의제기 진단 결과", "",
             (f"- 기준일 {as_of} · 입력: {source} · 탐지 실행 {rows[0][0].run_id if rows else '-'} · 이의제기 {len(rows)}건 · "
             f"{'처리 반영' if applied else '진단만 (--dry-run)'}"),
             "- 진단은 고객이 고른 유형이 아니라 저장된 탐지 결과·원천 재계산·결제 대사로 한다", "",
             "| 결론 | 건수 |", "|---|---:|"]
    lines += [f"| {CONCLUSION_NAMES[k]} | {v} |" for k, v in counts.items()]
    lines += ["", "| 이의제기 | 청구서 | 고객 유형 | 결론 | 사유 | 정정 금액 | 환불 금액 | 탐지 결과 | 상태 | 담당 |",
              "|---|---|---|---|---|---:|---:|---|---|---|"]
    for d, st in rows:
        lines.append(f"| {d.dispute_id} | {d.invoice_id} | {d.dispute_type} | {CONCLUSION_NAMES[d.conclusion.value]} | "
                     f"{d.reason_code or ''} | {d.correction_amount:+,} | {d.refund_amount:,} | {d.detection_id or ''} | "
                     f"{st['dispute_status']} | {st['assigned_staff_id'] or ''} |")
    lines += ["", "## 고객 안내 문장", ""]
    lines += [f"- **{d.dispute_id}**: {d.customer_message}" for d, _ in rows]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BILLING CHECK 이의제기 진단·처리")
    parser.add_argument("--target", choices=["dev", "test"], default="dev")
    parser.add_argument("--dry-run", action="store_true", help="진단만 하고 DB를 바꾸지 않는다")
    parser.add_argument("--output", type=Path, default=OUTPUT_DIR)
    args = parser.parse_args(argv)

    as_of = load_generation_config().as_of_date
    review_at, resolve_at = datetime.combine(as_of, REVIEW_TIME), datetime.combine(as_of, RESOLVE_TIME)
    try:
        from billing_check.db.connection import connect, database_name, url_for
        from billing_check.disputes import service

        source = f"DB {database_name(url_for(args.target))}"
        rows, changed = [], 0
        with connect(args.target) as conn:
            ctx = DiagnosisContext.from_db(conn, as_of)
            for i, dispute_id in enumerate(sorted(ctx.disputes)):
                d = diagnose(ctx, dispute_id)
                if not args.dry_run:
                    if service.get(conn, dispute_id)["dispute_status"] == DisputeStatus.RECEIVED:
                        service.start_review(conn, dispute_id, OPERATORS[i % len(OPERATORS)], review_at)
                        changed += 1
                    current = service.get(conn, dispute_id)
                    if not d.needs_correction and current["dispute_status"] == DisputeStatus.IN_REVIEW:
                        service.resolve_no_error(conn, dispute_id, current["assigned_staff_id"], resolve_at,
                                                 d.customer_message, as_of_date=as_of, context=ctx)
                        changed += 1
                rows.append((d, service.get(conn, dispute_id)))
    except DiagnosisError as exc:
        print(f"[중단] {exc}")
        return 2
    except Exception as exc:  # noqa: BLE001 — DB 접속 실패 등은 '실행 불가'로 알린다
        print(f"[중단] 실행할 수 없습니다: {type(exc).__name__}: {exc}")
        return 2

    summary: dict[str, int] = {}
    for d, _ in rows:
        summary[CONCLUSION_NAMES[d.conclusion.value]] = summary.get(CONCLUSION_NAMES[d.conclusion.value], 0) + 1
    status: dict[str, int] = {}
    for _, st in rows:
        status[st["dispute_status"]] = status.get(st["dispute_status"], 0) + 1
    print(f"[진단] 기준일 {as_of} · {source} · 이의제기 {len(rows)}건 · 탐지 실행 {rows[0][0].run_id if rows else '-'}")
    print("       " + ", ".join(f"{k} {v}" for k, v in summary.items()))
    print(f"[처리] {'하지 않음 (--dry-run)' if args.dry_run else f'상태 변경 {changed}건'} · 현재 상태: "
          + ", ".join(f"{k} {v}" for k, v in sorted(status.items())))
    folder = args.output / "reports"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "dispute_diagnosis.md").write_text(to_markdown(rows, as_of=as_of, source=source, applied=not args.dry_run),
                                                 encoding="utf-8", newline="\n")
    (folder / "dispute_diagnosis.csv").write_text(to_csv(rows), encoding="utf-8", newline="\n")
    print(f"[보고서] {folder / 'dispute_diagnosis.md'} (.csv 함께)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
