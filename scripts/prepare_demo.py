"""대시보드 시연 상태를 만든다 (S11 결정 H1): DB 초기화 → 앱 데이터 적재 → 탐지 1회.

사용법 (billing_check 폴더에서, 가상환경을 켜고 DB 컨테이너를 켠 뒤):
    python scripts/prepare_demo.py --yes            # 개발용 DB (데이터를 지우고 다시 쓰므로 --yes 필요)
    python scripts/prepare_demo.py --target test    # 테스트용 DB

결과: 이의제기 15건은 '접수', 청구 오류 24건은 정정 전 → 대시보드에서 처음부터 처리해 볼 수 있다.
나머지는 언제든 scripts/process_disputes.py · process_corrections.py로 마저 처리할 수 있다.
안전장치: DB 이름이 _dev·_test로 끝나지 않으면 실행하지 않는다. 정답 데이터는 적재하지 않는다.
종료 코드: 성공 0 / 실행 불가 2
"""

from __future__ import annotations

import argparse
import sys

from billing_check.config import APP_DATA_DIR, load_generation_config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BILLING CHECK 대시보드 시연 상태 만들기")
    parser.add_argument("--target", choices=["dev", "test"], default="dev")
    parser.add_argument("--yes", action="store_true", help="개발용 DB를 지우고 다시 쓸 때 필요")
    args = parser.parse_args(argv)
    if args.target == "dev" and not args.yes:
        print("[중단] 개발용 DB의 모든 데이터(탐지·이의제기 처리·정정 포함)를 지우고 다시 만듭니다. 계속하려면 --yes를 붙이세요.")
        return 2
    try:
        from billing_check.db.connection import connect, database_name, url_for
        from billing_check.db.loader import load_app_data_into_db, reset_schema, table_counts
        from billing_check.detection.runner import run_and_save

        name = database_name(url_for(args.target))
        with connect(args.target) as conn:
            reset_schema(conn)
            load_app_data_into_db(conn, APP_DATA_DIR)
            result = run_and_save(conn, load_generation_config().as_of_date)
            counts = table_counts(conn)
            status = dict(conn.execute("SELECT dispute_status, count(*) FROM disputes GROUP BY 1").fetchall())
    except Exception as exc:  # noqa: BLE001 — DB 접속 실패 등은 '실행 불가'로 알린다
        print(f"[중단] 실행할 수 없습니다: {type(exc).__name__}: {exc}")
        return 2
    print(f"[시연 준비] DB {name}: 초기화 → 적재(청구서 {counts['invoices']}건) → 탐지 {result.run_id} "
          f"({len(result.findings)}건)")
    print(f"           이의제기 {status} · 정정 {counts['corrections']}건 · 처리 이력 {counts['status_history']}행")
    print("[다음] streamlit run dashboard/app.py --server.port 8502")
    return 0


if __name__ == "__main__":
    sys.exit(main())
