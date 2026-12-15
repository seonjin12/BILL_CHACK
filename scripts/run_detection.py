"""오류 탐지를 실행하고 결과를 DB에 저장한다 (S7).

사용법 (billing_check 폴더에서, 가상환경을 켜고 DB 컨테이너를 켠 뒤):
    python scripts/run_detection.py                         # 개발용 DB에서 읽어 탐지 → 새 실행 번호로 저장
    python scripts/run_detection.py --dry-run               # 저장하지 않고 결과만 확인
    python scripts/run_detection.py --dry-run --source file # DB 없이 output/app_data 파일로 확인

입력은 원천·청구·결제 데이터와 기준일뿐이다. 정답 데이터는 읽지 않는다.
실행할 때마다 새 실행 번호(RUN-<기준일>-NN)로 결과를 추가하고, 이전 실행 결과는 지우지 않는다.
결과: 화면에 규칙별 건수, output/reports/detection_report.md에 보고서
종료 코드: 성공 0 / 실행 불가(데이터 없음·형식 오류·DB 접속 불가·입력 오류) 2
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from billing_check.codes import RuleCode
from billing_check.config import OUTPUT_DIR, load_generation_config
from billing_check.detection.data import DetectionInputError
from billing_check.detection.finding import Finding
from billing_check.detection.runner import (
    DetectionSourceError,
    data_from_db,
    data_from_loaded,
    detect_all,
    detected_at,
)
from billing_check.validation.loading import load_app_data

RULE_NAMES = {"R01": "요율 오류", "R02": "사용량 오류", "R03": "중복 청구", "R04": "과소 청구(할인 과다)",
              "R05": "미결제", "R06": "결제 불일치", "R07": "비정상 청구 증가(경고)"}


def render_report(findings: list[Finding], *, as_of, source: str, run_id: str | None) -> str:
    saved = f"`{run_id}`로 저장" if run_id else "저장하지 않음 (--dry-run)"
    lines = ["# 오류 탐지 결과", "",
             f"- 기준일: {as_of} · 입력: {source} · 실행 번호: {saved} · 결과 {len(findings)}건",
             "- 금액 영향: 청구 규칙은 청구액 − 원천 재계산 금액(+과다 / −과소), 수납 규칙은 수납액 − 청구액, 경고는 0", "",
             "| 규칙 | 이름 | 건수 | 대상 청구서 | 금액 영향 합계(청구서당 1회) |", "|---|---|---:|---:|---:|"]
    for code in RuleCode:
        fs = [f for f in findings if f.rule_code is code]
        per_invoice = {f.invoice_id: f.impact_amount for f in fs}
        lines.append(f"| {code.value} | {RULE_NAMES[code.value]} | {len(fs)} | {len(per_invoice)} | "
                     f"{sum(per_invoice.values()):+,}원 |")
    for code in RuleCode:
        fs = [f for f in findings if f.rule_code is code]
        lines += ["", f"## {code.value} {RULE_NAMES[code.value]} ({len(fs)}건)", ""]
        if not fs:
            lines.append("없음")
            continue
        lines += ["| 청구서 | 줄 | 기대 | 실제 | 금액 영향 | 설명 |", "|---|---|---:|---:|---:|---|"]
        for f in fs:
            lines.append(f"| {f.invoice_id} | {f.line_id or ''} | {f.expected_value or ''} | {f.actual_value or ''} | "
                         f"{f.impact_amount:+,} | {f.evidence['explanation']} |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BILLING CHECK 오류 탐지")
    parser.add_argument("--target", choices=["dev", "test"], default="dev")
    parser.add_argument("--source", choices=["db", "file"], default="db", help="file은 --dry-run과 함께만 쓸 수 있다")
    parser.add_argument("--dry-run", action="store_true", help="저장하지 않고 결과만 확인")
    parser.add_argument("--output", type=Path, default=OUTPUT_DIR)
    args = parser.parse_args(argv)
    if args.source == "file" and not args.dry_run:
        print("[중단] 파일에서 읽은 결과는 저장하지 않습니다. --dry-run을 붙이거나 --source db를 쓰세요.")
        return 2

    as_of = load_generation_config().as_of_date
    run_id = None
    try:
        if args.source == "file":
            folder = args.output / "app_data"
            if not folder.exists():
                print(f"[중단] {folder}이(가) 없습니다.")
                return 2
            data, source = data_from_loaded(load_app_data(folder), as_of), f"파일 {folder}"
            findings = detect_all(data)
        else:
            from billing_check.db import repository
            from billing_check.db.connection import connect, database_name, url_for

            source = f"DB {database_name(url_for(args.target))}"
            with connect(args.target) as conn:
                data = data_from_db(conn, as_of)
                findings = detect_all(data)
                if not args.dry_run:
                    run_id, _ = repository.save_run(conn, findings, as_of_date=as_of, detected_at=detected_at(data))
                    runs = repository.run_ids(conn)
    except (DetectionInputError, DetectionSourceError) as exc:
        print(f"[중단] {exc}")
        return 2
    except Exception as exc:  # noqa: BLE001 — DB 접속 실패 등은 '실행 불가'로 알린다
        print(f"[중단] 실행할 수 없습니다: {type(exc).__name__}: {exc}")
        return 2

    counts = {code.value: sum(f.rule_code is code for f in findings) for code in RuleCode}
    print(f"[탐지] 기준일 {as_of} · {source} · 결과 {len(findings)}건")
    print("       " + ", ".join(f"{k} {v}" for k, v in counts.items()))
    if run_id:
        print(f"[저장] {run_id} (지금까지 실행 {len(runs)}회, 이전 결과는 그대로)")
    else:
        print("[저장] 하지 않음 (--dry-run)")
    report = args.output / "reports" / "detection_report.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(render_report(findings, as_of=as_of, source=source, run_id=run_id), encoding="utf-8", newline="\n")
    print(f"[보고서] {report}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
