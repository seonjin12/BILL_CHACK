"""청구 오류 청구서를 정정하고, 정정 필요 이의제기를 종결한다 (S10).

사용법 (billing_check 폴더에서, 가상환경을 켜고 DB 컨테이너를 켠 뒤, 탐지·이의제기 처리를 먼저 해 둔다):
    python scripts/process_corrections.py --dry-run   # 정정 금액만 보기 (DB를 바꾸지 않음)
    python scripts/process_corrections.py             # 정정 요청 → 승인 → 이의제기 정정 후 종결

처리 (결정 G2·G9·G10):
  - 저장된 최신 탐지 실행에서 청구 오류(R01~R04)가 있는 청구서마다 정정 1건. 근거 탐지는 R01→R04 순 첫 번째
  - 요청 기준일 10:30 (이의제기 건은 배정 담당자, 나머지는 S01 → S02 → S03 순환), 승인 15:00 (S04)
  - 정정이 승인된 '검토 중' 이의제기는 배정 담당자가 16:00에 정정 후 종결
  - 이미 정정된 청구서(정정 금액 0)는 건너뛰고, 요청 중인 정정은 승인만 한다 (다시 실행해도 같은 결과)
원본 청구서·청구 상세·결제는 바꾸지 않는다. 정답 데이터는 읽지 않는다.
결과: 화면, output/reports/corrections.md · .csv
종료 코드: 성공 0 / 실행 불가(DB 접속 불가·탐지 결과 없음·재계산 불일치) 2
"""

from __future__ import annotations

import argparse
import csv
import io
import sys
from datetime import datetime, time
from pathlib import Path

from billing_check.codes import CORRECTABLE_RULES, DisputeStatus, RuleCode
from billing_check.config import OUTPUT_DIR, load_generation_config
from billing_check.corrections.amounts import SETTLEMENT_NAMES, settlement_method

OPERATORS = ("S01", "S02", "S03")
APPROVER = "S04"
REQUEST_TIME, APPROVE_TIME, RESOLVE_TIME = time(10, 30), time(15, 0), time(16, 0)
CSV_COLUMNS = ["correction_id", "invoice_id", "dispute_id", "detection_id", "reason_code", "before_supply_amount",
               "before_vat_amount", "before_total_amount", "after_supply_amount", "after_vat_amount",
               "after_total_amount", "correction_amount", "settlement_method", "correction_status", "requested_by",
               "requested_at", "approved_by", "processed_at"]


class ProcessError(RuntimeError):
    pass


def targets(detections: list[dict]) -> dict[str, dict]:
    """청구서 → 근거 탐지 (R01→R04 순, 같은 규칙이면 detection_id 순 첫 번째)."""
    out: dict[str, dict] = {}
    rules = {r.value for r in CORRECTABLE_RULES}
    for d in sorted(detections, key=lambda d: (d["invoice_id"], d["rule_code"], d["detection_id"])):
        if d["rule_code"] in rules and d["severity"] == "ERROR":
            out.setdefault(d["invoice_id"], d)
    return out


def correction_rows(conn) -> list[dict]:
    cur = conn.execute(f"SELECT {', '.join(CSV_COLUMNS)} FROM corrections ORDER BY correction_id")
    return [dict(zip(CSV_COLUMNS, r, strict=True)) for r in cur.fetchall()]


def to_csv(rows: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, CSV_COLUMNS, lineterminator="\n")
    w.writeheader()
    for r in rows:
        w.writerow({k: "" if r.get(k) is None else r[k] for k in CSV_COLUMNS})
    return buf.getvalue()


def to_markdown(rows: list[dict], *, as_of, source: str, run_id: str, applied: bool) -> str:
    dec = [r for r in rows if int(r["correction_amount"]) < 0]
    inc = [r for r in rows if int(r["correction_amount"]) > 0]
    lines = ["# 청구 정정 결과", "",
             f"- 기준일 {as_of} · 입력: {source} · 탐지 실행 {run_id} · {'처리 반영' if applied else '정정 금액만 (--dry-run)'}",
             "- 정정 금액 = 정정 후(원천 재계산) − 정정 전(원 청구서 + 승인된 정정). 음수 = 감액. 원본 청구서는 바꾸지 않는다", "",
             "| 구분 | 건수 | 합계 |", "|---|---:|---:|",
             f"| 감액 | {len(dec)} | {sum(int(r['correction_amount']) for r in dec):+,}원 |",
             f"| 추가 청구 | {len(inc)} | {sum(int(r['correction_amount']) for r in inc):+,}원 |", "",
             "| 정정 | 청구서 | 이의제기 | 근거 탐지 | 사유 | 정정 전 | 정정 후 | 정정 금액 | 공급가액 | 부가세 | 정산 | 상태 | 요청 | 승인 |",
             "|---|---|---|---|---|---:|---:|---:|---:|---:|---|---|---|---|"]
    for r in rows:
        ds = int(r["after_supply_amount"]) - int(r["before_supply_amount"])
        dv = int(r["after_vat_amount"]) - int(r["before_vat_amount"])
        lines.append(
            f"| {r.get('correction_id') or '-'} | {r['invoice_id']} | {r.get('dispute_id') or ''} | {r['detection_id']} | "
            f"{r['reason_code']} | {int(r['before_total_amount']):,} | {int(r['after_total_amount']):,} | "
            f"{int(r['correction_amount']):+,} | {ds:+,} | {dv:+,} | {r['settlement_method']} | "
            f"{r.get('correction_status') or '(미리 보기)'} | {r.get('requested_by') or ''} | {r.get('approved_by') or ''} |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BILLING CHECK 청구 정정 처리")
    parser.add_argument("--target", choices=["dev", "test"], default="dev")
    parser.add_argument("--dry-run", action="store_true", help="정정 금액만 계산하고 DB를 바꾸지 않는다")
    parser.add_argument("--output", type=Path, default=OUTPUT_DIR)
    args = parser.parse_args(argv)

    as_of = load_generation_config().as_of_date
    at = {k: datetime.combine(as_of, t) for k, t in
          (("request", REQUEST_TIME), ("approve", APPROVE_TIME), ("resolve", RESOLVE_TIME))}
    try:
        from billing_check.codes import RULE_REASON
        from billing_check.corrections import service as corrections
        from billing_check.db.connection import connect, database_name, url_for
        from billing_check.disputes import service as disputes
        from billing_check.disputes.diagnosis import DiagnosisContext, DiagnosisError

        source = f"DB {database_name(url_for(args.target))}"
        requested = approved = resolved = 0
        with connect(args.target) as conn:
            try:
                ctx = DiagnosisContext.from_db(conn, as_of)
            except DiagnosisError as exc:
                raise ProcessError(str(exc)) from exc
            dispute_of = {d["invoice_id"]: d["dispute_id"] for d in ctx.disputes.values()}
            planned = []
            for i, (iid, det) in enumerate(targets(ctx.detections).items()):
                view = ctx.data.views[iid]
                if int(det["impact_amount"]) != view.impact:
                    raise ProcessError(f"{iid}: 저장된 탐지 결과({ctx.run_id})가 지금 재계산과 다릅니다. 탐지를 다시 실행하세요.")
                pending = conn.execute("SELECT correction_id FROM corrections WHERE invoice_id = %s "
                                       "AND correction_status = 'REQUESTED'", (iid,)).fetchone()
                amounts = corrections.preview(conn, iid, ctx.data)
                if args.dry_run:
                    if amounts.correction_amount != 0:
                        b, a = amounts.before, amounts.after
                        planned.append({
                            "invoice_id": iid, "dispute_id": dispute_of.get(iid), "detection_id": det["detection_id"],
                            "reason_code": RULE_REASON[RuleCode(det["rule_code"])].value,
                            "before_supply_amount": b.supply, "before_vat_amount": b.vat, "before_total_amount": b.total,
                            "after_supply_amount": a.supply, "after_vat_amount": a.vat, "after_total_amount": a.total,
                            "correction_amount": amounts.correction_amount,
                            "settlement_method": settlement_method(amounts.correction_amount,
                                                                   view.contract["contract_status"]).value})
                    continue
                if pending is None and amounts.correction_amount != 0:
                    dispute_id = dispute_of.get(iid)
                    dispute = disputes.get(conn, dispute_id) if dispute_id else None
                    linked = dispute_id if dispute and dispute["dispute_status"] == DisputeStatus.IN_REVIEW else None
                    requester = dispute["assigned_staff_id"] if linked else OPERATORS[i % len(OPERATORS)]
                    cid = corrections.request_correction(conn, iid, det["detection_id"], requester, at["request"],
                                                         data=ctx.data, dispute_id=linked)
                    pending = (cid,)
                    requested += 1
                if pending is not None:
                    corrections.approve(conn, pending[0], APPROVER, at["approve"])
                    approved += 1
            if not args.dry_run:
                for dispute_id in sorted(ctx.disputes):
                    d = disputes.get(conn, dispute_id)
                    has_approved = conn.execute("SELECT 1 FROM corrections WHERE dispute_id = %s AND "
                                                "correction_status = 'APPROVED'", (dispute_id,)).fetchone()
                    if d["dispute_status"] == DisputeStatus.IN_REVIEW and has_approved:
                        disputes.resolve_with_correction(conn, dispute_id, d["assigned_staff_id"], at["resolve"])
                        resolved += 1
                rows = correction_rows(conn)
            else:
                rows = planned
            status = dict(conn.execute("SELECT dispute_status, count(*) FROM disputes GROUP BY 1 ORDER BY 1").fetchall())
    except ProcessError as exc:
        print(f"[중단] {exc}")
        return 2
    except Exception as exc:  # noqa: BLE001 — DB 접속 실패 등은 '실행 불가'로 알린다
        print(f"[중단] 실행할 수 없습니다: {type(exc).__name__}: {exc}")
        return 2

    total = sum(int(r["correction_amount"]) for r in rows)
    print(f"[정정] 기준일 {as_of} · {source} · 탐지 실행 {ctx.run_id} · 정정 {len(rows)}건 · 합계 {total:+,}원")
    by_method: dict[str, int] = {}
    for r in rows:
        name = SETTLEMENT_NAMES.get(r["settlement_method"], r["settlement_method"])
        by_method[name] = by_method.get(name, 0) + 1
    print("       " + ", ".join(f"{k} {v}" for k, v in by_method.items()))
    if args.dry_run:
        print("[처리] 하지 않음 (--dry-run)")
    else:
        print(f"[처리] 요청 {requested}건 · 승인 {approved}건 · 이의제기 정정 후 종결 {resolved}건")
    print("[이의제기] " + ", ".join(f"{k} {v}" for k, v in status.items()))
    folder = args.output / "reports"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "corrections.md").write_text(to_markdown(rows, as_of=as_of, source=source, run_id=ctx.run_id,
                                                       applied=not args.dry_run), encoding="utf-8", newline="\n")
    (folder / "corrections.csv").write_text(to_csv(rows), encoding="utf-8", newline="\n")
    print(f"[보고서] {folder / 'corrections.md'} (.csv 함께)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
