"""통합 테스트 준비물 — **테스트용 DB(billing_check_test)만** 쓴다 (S5 결정 B8·B9).

DB에 접속할 수 없으면(컨테이너가 꺼져 있는 등) 이유를 표시하고 이 폴더의 테스트를 모두 건너뛴다.
단위 테스트(tests/unit)는 영향이 없다.
"""

import pytest

from billing_check.db.connection import connect, is_reachable
from billing_check.db.loader import load_app_data_into_db, reset_schema


def pytest_collection_modifyitems(items):
    for item in items:
        if "tests/integration" in item.nodeid.replace("\\", "/"):
            item.add_marker(pytest.mark.integration)


@pytest.fixture(scope="session")
def test_db():
    ok, reason = is_reachable("test")
    if not ok:
        pytest.skip(f"테스트용 DB에 접속할 수 없어 통합 테스트를 건너뜁니다 — {reason}. "
                    "billing_check 폴더에서 'docker compose up -d'로 DB를 켠 뒤 다시 실행하세요.")
    with connect("test") as conn:
        yield conn


@pytest.fixture(scope="session")
def loaded_db(test_db, saved_output):
    """초기화 후 공유 생성 결과(app_data)를 적재한 테스트 DB."""
    reset_schema(test_db)
    load_app_data_into_db(test_db, saved_output / "app_data")
    return test_db
