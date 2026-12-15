"""output/app_data를 DB에 적재하고 검증한다 (S5).

사용법 (billing_check 폴더에서, 가상환경을 켜고 DB 컨테이너를 켠 뒤):
    python scripts/load_db.py --target dev                    # 비어 있는 개발용 DB에 적재
    python scripts/load_db.py --target dev --reset --yes      # 초기화 후 적재

검증:
  ① 행 수 = CSV  ② DB → CSV 왕복 비교  ③ DB에서 꺼낸 데이터로 S4 무결성 검사
  ④ (ground_truth가 있으면) 정답 기반 품질 검사 — 정답은 비교에만 쓰고 DB에는 넣지 않는다
종료 코드: 성공 0 / 검증 실패 1 / 실행 불가(안전장치·데이터 없음·DB가 비어 있지 않음) 2
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from billing_check.config import OUTPUT_DIR, load_generation_config
from billing_check.db.connection import UnsafeDatabaseError, connect, database_name, url_for
from billing_check.db.loader import (
    NotEmptyError,
    compare_round_trip,
    db_objects,
    integrity_on_db,
    load_app_data_into_db,
    reset_schema,
)
from billing_check.generator.quality import load_ground_truth, run_quality_checks


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BILLING CHECK DB 적재")
    parser.add_argument("--target", choices=["dev", "test"], required=True)
    parser.add_argument("--output", type=Path, default=OUTPUT_DIR, help="적재할 output 폴더 (기본: billing_check/output)")
    parser.add_argument("--reset", action="store_true", help="적재 전에 DB를 초기화")
    parser.add_argument("--yes", action="store_true", help="개발용 DB를 초기화할 때 필요")
    args = parser.parse_args(argv)

    app_data = args.output / "app_data"
    if not app_data.exists():
        print(f"[중단] {app_data}이(가) 없습니다. 먼저 scripts/generate_data.py로 데이터를 만드세요.")
        return 2
    try:
        name = database_name(url_for(args.target))
    except UnsafeDatabaseError as exc:
        print(f"[중단] {exc}")
        return 2
    if args.reset and args.target == "dev" and not args.yes:
        print(f"[중단] 개발용 DB({name})를 초기화하려면 --yes를 붙이세요.")
        return 2

    config = load_generation_config()
    with connect(args.target) as conn:
        if args.reset:
            reset_schema(conn)
        try:
            counts = load_app_data_into_db(conn, app_data)
        except NotEmptyError as exc:
            print(f"[중단] {exc} (예: --reset --yes)")
            return 2
        rt = compare_round_trip(conn, app_data)
        loaded, integrity = integrity_on_db(conn, config)
        objects = db_objects(conn)

    results = list(integrity)
    gt_dir = args.output / "ground_truth"
    if gt_dir.exists() and all(r.passed for r in integrity if r.code == "T00"):
        results += run_quality_checks(loaded, load_ground_truth(gt_dir), config)

    print(f"[적재] {name}: " + ", ".join(f"{t} {n:,}" for t, n in counts.items()))
    print(f"[왕복] 바이트 동일 {len(rt.byte_identical)}개, 행 순서만 다름 {len(rt.identical_after_pk_sort)}개"
          f"({', '.join(rt.identical_after_pk_sort) or '-'}), 다름 {len(rt.different)}개({', '.join(rt.different) or '-'})")
    print(f"[검사] {sum(r.passed for r in results)} / {len(results)} 통과")
    for r in results:
        if not r.passed:
            print(f"  ❌ {r.code} {r.title}: 위반 {len(r.violations)}건")
    gt_tables = [t for t in objects["tables"] if t.startswith("gt_")]
    print(f"[정답 분리] DB의 표 {len(objects['tables'])}개·뷰 {len(objects['views'])}개, 정답 표 {len(gt_tables)}개")

    ok = not rt.different and all(r.passed for r in results) and not gt_tables
    print(f"\n[{'완료' if ok else '실패'}]")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
