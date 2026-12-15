"""output/ 데이터를 검사하고 결과표를 보여 준다 (S4).

사용법 (billing_check 폴더에서, 가상환경을 켠 뒤):
    python scripts/validate_data.py
    python scripts/validate_data.py --output 다른/폴더

- 무결성 검사(T00~T13·T20·T22-a)는 app_data만 보고, 품질 검사(T14·T15·T17·T18·T23)는 ground_truth도 함께 본다.
- 데이터 파일(app_data·ground_truth)은 읽기만 한다. 결과표는 output/reports/integrity_report.md에 저장한다(매번 덮어씀).
- 모든 검사를 통과하면 종료 코드 0, 하나라도 실패하면 1.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from billing_check.config import OUTPUT_DIR, load_generation_config
from billing_check.generator.quality import load_ground_truth, run_quality_checks
from billing_check.validation.integrity import IntegrityContext, run_integrity_checks
from billing_check.validation.loading import load_app_data

KST = timezone(timedelta(hours=9), "KST")
MAX_EXAMPLES = 5


def build_report(results, folder: Path) -> str:
    now = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST")
    passed = sum(r.passed for r in results)
    lines = [
        "# 데이터 무결성·품질 검사 결과",
        "",
        f"- 실행: {now}",
        f"- 대상: `{folder}`",
        f"- 결과: **{passed} / {len(results)} 통과**",
        "",
        "| 코드 | 검사 | 결과 | 위반 |",
        "|---|---|---|---|",
    ]
    lines += [f"| {r.code} | {r.title} | {'✅ 통과' if r.passed else '❌ 실패'} | {len(r.violations)} |" for r in results]
    failed = [r for r in results if not r.passed]
    if failed:
        lines += ["", "## 위반 예시 (검사당 최대 5건)"]
        for r in failed:
            lines += ["", f"### {r.code} {r.title}", "", "| 표 | 행 | 컬럼 | 값 | 내용 |", "|---|---|---|---|---|"]
            for v in r.violations.head(MAX_EXAMPLES).itertuples():
                lines.append(f"| {v.table} | {v.row_id} | {v.column} | {v.value} | {v.message} |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BILLING CHECK 데이터 검사")
    parser.add_argument("--output", type=Path, default=OUTPUT_DIR, help="검사할 output 폴더 (기본: billing_check/output)")
    args = parser.parse_args(argv)

    if not (args.output / "app_data").exists():
        print(f"[중단] {args.output / 'app_data'}이(가) 없습니다. 먼저 scripts/generate_data.py로 데이터를 만드세요.")
        return 2

    config = load_generation_config()
    app = load_app_data(args.output / "app_data")
    results = run_integrity_checks(app, IntegrityContext.from_config(config))
    if (args.output / "ground_truth").exists() and all(r.passed for r in results if r.code == "T00"):
        results += run_quality_checks(app, load_ground_truth(args.output / "ground_truth"), config)

    report = build_report(results, args.output)
    reports = args.output / "reports"
    reports.mkdir(exist_ok=True)
    (reports / "integrity_report.md").write_text(report, encoding="utf-8", newline="\n")

    for r in results:
        print(f"  {r.code:<6} {'통과' if r.passed else '실패'}  위반 {len(r.violations):>4}  {r.title}")
    ok = all(r.passed for r in results)
    print(f"\n[{'완료' if ok else '실패'}] {sum(r.passed for r in results)} / {len(results)} 통과 — 리포트: {reports / 'integrity_report.md'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
