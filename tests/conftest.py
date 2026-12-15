"""여러 테스트 파일이 함께 쓰는 준비물(fixture)."""

import json
from pathlib import Path

import pytest

from billing_check.billing.rates import Rate

FIXTURES_DIR = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="session")
def hand_examples() -> dict:
    """설계서의 손 계산 예시 (tests/fixtures/hand_examples.json)."""
    with open(FIXTURES_DIR / "hand_examples.json", encoding="utf-8") as f:
        return json.load(f)


@pytest.fixture(scope="session")
def rate_card(hand_examples) -> list[Rate]:
    """설계서 STEP 2 ③의 요율표 10행."""
    return [Rate.from_record(r) for r in hand_examples["rate_card"]]


@pytest.fixture(scope="session")
def example(hand_examples):
    """example("3.3")처럼 id로 예시 하나를 꺼낸다."""
    by_id = {e["id"]: e for e in hand_examples["examples"]}
    return by_id.__getitem__


# ---------------------------------------------------------------------------
# 생성 결과 공유 (S4 결정 V6) — 테스트 전체에서 한 번만 만든다
# 이 객체들은 읽기 전용으로만 써야 한다. 고쳐 보는 테스트는 copy.deepcopy로 사본을 만든다.
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def pipeline_data():
    """S3-a~S3-f 전체 생성 결과 (run_pipeline 한 번)."""
    from billing_check.generator.pipeline import run_pipeline

    return run_pipeline()


@pytest.fixture(scope="session")
def saved_output(pipeline_data, tmp_path_factory):
    """pipeline_data를 임시 폴더에 저장한 output (프로젝트 output/은 건드리지 않는다)."""
    from billing_check.generator.writer import save_outputs

    folder = tmp_path_factory.mktemp("shared") / "output"
    save_outputs(pipeline_data, folder)
    return folder


@pytest.fixture(scope="session")
def design_schema() -> dict[str, list[tuple[str, str]]]:
    """설계서 STEP 1 '1.2 테이블별 컬럼' 표 → {표: [(컬럼, SQL 타입)]}."""
    import re

    text = (Path(__file__).parents[1] / "docs" / "BILLING_CHECK_데이터설계서.md").read_text(encoding="utf-8")
    section = text[text.index("### 1.2 테이블별 컬럼"): text.index("### 1.3 테이블 간 관계")]
    schema = {}
    for block in re.split(r"\n#### ", section)[1:]:
        table = re.match(r"[①-⑬] (\w+)", block).group(1)
        schema[table] = re.findall(r"^\| ([a-z_]+) \| ([A-Z]+)", block, flags=re.MULTILINE)
    return schema
