"""DB를 초기화한다: 모든 표·뷰를 지우고 sql/01_schema.sql, 02_views.sql로 다시 만든다 (S5).

사용법 (billing_check 폴더에서, 가상환경을 켜고 DB 컨테이너를 켠 뒤):
    python scripts/reset_db.py --target test          # 테스트용 DB 초기화
    python scripts/reset_db.py --target dev --yes     # 개발용 DB 초기화 (데이터가 지워지므로 --yes 필요)

안전장치: DB 이름이 _dev·_test로 끝나지 않으면 실행하지 않는다.
"""

from __future__ import annotations

import argparse
import sys

from billing_check.db.connection import UnsafeDatabaseError, connect, database_name, url_for
from billing_check.db.loader import db_objects, reset_schema


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BILLING CHECK DB 초기화")
    parser.add_argument("--target", choices=["dev", "test"], required=True)
    parser.add_argument("--yes", action="store_true", help="개발용 DB를 초기화할 때 필요 (데이터 삭제 확인)")
    args = parser.parse_args(argv)

    try:
        name = database_name(url_for(args.target))
    except UnsafeDatabaseError as exc:
        print(f"[중단] {exc}")
        return 2
    if args.target == "dev" and not args.yes:
        print(f"[중단] 개발용 DB({name})의 데이터가 모두 지워집니다. 정말 초기화하려면 --yes를 붙이세요.")
        return 2

    with connect(args.target) as conn:
        reset_schema(conn)
        objects = db_objects(conn)
    print(f"[완료] {name} 초기화 — 표 {len(objects['tables'])}개, 뷰 {len(objects['views'])}개")
    return 0


if __name__ == "__main__":
    sys.exit(main())
