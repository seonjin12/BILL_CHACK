"""설정 읽기.

- 가상 데이터 생성 설정: config/generation.toml → GenerationConfig
- DB 접속 정보(비밀): .env → DatabaseSettings  (S5 단계부터 사용)
- 프로젝트 경로 상수

설정을 읽을 때 설계서와 맞지 않는 값(합계 불일치 등)이 있으면 바로 ConfigError를 낸다.
잘못된 설정으로 데이터를 만든 뒤에 발견하는 것보다 훨씬 빨리 원인을 찾을 수 있다.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

from billing_check.codes import CustomerType, PlanId, ScenarioCode

# ---------------------------------------------------------------------------
# 경로
# ---------------------------------------------------------------------------

PROJECT_ROOT = Path(__file__).resolve().parents[2]
"""billing_check/ 폴더 (src/billing_check/config.py 기준 두 단계 위)"""

GENERATION_CONFIG_PATH = PROJECT_ROOT / "config" / "generation.toml"
HOLIDAYS_CONFIG_PATH = PROJECT_ROOT / "config" / "holidays_kr_2026.toml"  # 공휴일 (S3-f)
ENV_PATH = PROJECT_ROOT / ".env"

OUTPUT_DIR = PROJECT_ROOT / "output"
APP_DATA_DIR = OUTPUT_DIR / "app_data"  # 앱 DB에 적재할 CSV
GROUND_TRUTH_DIR = OUTPUT_DIR / "ground_truth"  # 정답 CSV — 생성기와 평가 모듈만 쓴다
REPORTS_DIR = OUTPUT_DIR / "reports"


class ConfigError(ValueError):
    """설정 값이 설계서 규칙과 맞지 않을 때."""


# ---------------------------------------------------------------------------
# 월 계산 도우미 ("YYYY-MM" 문자열)
# ---------------------------------------------------------------------------


def month_range(first: str, last: str) -> tuple[str, ...]:
    """first부터 last까지의 월 목록. 예) ("2025-11", "2025-12", ...)"""
    year, month = (int(x) for x in first.split("-"))
    end_year, end_month = (int(x) for x in last.split("-"))
    months = []
    while (year, month) <= (end_year, end_month):
        months.append(f"{year:04d}-{month:02d}")
        month += 1
        if month == 13:
            year, month = year + 1, 1
    return tuple(months)


# ---------------------------------------------------------------------------
# 생성 설정
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CustomerGroups:
    """고객 그룹 G1~G4 (설계서 5.1.1 ②·③). 월 딕셔너리는 {"YYYY-MM": 인원}."""

    g1_single: int
    g2_two_contracts: int
    g2_second_from_start: int
    g2_second_added: dict[str, int]
    g3_churned: int
    g3_termination: dict[str, int]
    g4_new: int
    g4_start: dict[str, int]

    @property
    def total_customers(self) -> int:
        return self.g1_single + self.g2_two_contracts + self.g3_churned + self.g4_new

    @property
    def total_contracts(self) -> int:
        return self.total_customers + self.g2_two_contracts

    def planned_monthly_invoices(self, usage_months: tuple[str, ...]) -> dict[str, int]:
        """그룹 규칙만으로 계산한 월별 청구서 수. 청구서 = 그 달에 유효한 계약 수.

        - 해지 계약: 해지 월까지 청구 (말일 종료라 마지막 달도 한 달 전체)
        - 신규·추가 계약: 시작 월부터 청구
        """
        planned = {}
        for m in usage_months:
            always_active = self.g1_single + self.g2_two_contracts + self.g2_second_from_start
            churned_still_active = sum(n for end, n in self.g3_termination.items() if m <= end)
            new_started = sum(n for start, n in self.g4_start.items() if start <= m)
            added_started = sum(n for start, n in self.g2_second_added.items() if start <= m)
            planned[m] = always_active + churned_still_active + new_started + added_started
        return planned


@dataclass(frozen=True)
class ExpectedCounts:
    """검증 기준값 (설계서 5.1.1 ④, T20)."""

    customers: int
    contracts: int
    invoices: int
    invoice_lines: int
    usage_records: int
    monthly_invoices: dict[str, int]


@dataclass(frozen=True)
class GenerationConfig:
    master_seed: int
    as_of_date: date
    usage_months: tuple[str, ...]
    invoice_day: int
    due_day: int
    groups: CustomerGroups
    customer_types: dict[CustomerType, int]
    plan_contracts: dict[PlanId, int]
    scenario_counts: dict[ScenarioCode, int]
    dispute_counts: dict[ScenarioCode, int]
    expected: ExpectedCounts

    @property
    def total_injections(self) -> int:
        return sum(self.scenario_counts.values())


def load_generation_config(path: Path = GENERATION_CONFIG_PATH) -> GenerationConfig:
    """generation.toml을 읽고 검증한다. 문제가 있으면 모든 문제를 모아 ConfigError로 알린다."""
    with open(path, "rb") as f:
        raw = tomllib.load(f)

    try:
        groups_raw = raw["customer_groups"]
        groups = CustomerGroups(
            g1_single=groups_raw["g1_single"]["customers"],
            g2_two_contracts=groups_raw["g2_two_contracts"]["customers"],
            g2_second_from_start=groups_raw["g2_two_contracts"]["second_contract_from_start"],
            g2_second_added=dict(groups_raw["g2_two_contracts"]["second_contract_added"]),
            g3_churned=groups_raw["g3_churned"]["customers"],
            g3_termination=dict(groups_raw["g3_churned"]["termination"]),
            g4_new=groups_raw["g4_new"]["customers"],
            g4_start=dict(groups_raw["g4_new"]["start"]),
        )
        general = raw["general"]
        exp = raw["expected_counts"]
        config = GenerationConfig(
            master_seed=general["master_seed"],
            as_of_date=general["as_of_date"],
            usage_months=month_range(general["first_usage_month"], general["last_usage_month"]),
            invoice_day=raw["billing_schedule"]["invoice_day"],
            due_day=raw["billing_schedule"]["due_day"],
            groups=groups,
            customer_types={CustomerType(k): v for k, v in raw["customer_types"].items()},
            plan_contracts={PlanId(k): v for k, v in raw["plan_contracts"].items()},
            scenario_counts={ScenarioCode(k): v for k, v in raw["scenario_counts"].items()},
            dispute_counts={ScenarioCode(k): v for k, v in raw["dispute_counts"].items()},
            expected=ExpectedCounts(
                customers=exp["customers"],
                contracts=exp["contracts"],
                invoices=exp["invoices"],
                invoice_lines=exp["invoice_lines"],
                usage_records=exp["usage_records"],
                monthly_invoices=dict(exp["monthly_invoices"]),
            ),
        )
    except KeyError as exc:
        raise ConfigError(f"{path.name}에 필요한 항목이 없습니다: {exc}") from exc
    except ValueError as exc:  # 허용되지 않은 코드값 (예: 오타 난 요금제 이름)
        raise ConfigError(f"{path.name}의 코드값이 올바르지 않습니다: {exc}") from exc

    problems = validate_generation_config(config)
    if problems:
        raise ConfigError("설정 검증 실패:\n" + "\n".join(f"- {p}" for p in problems))
    return config


def validate_generation_config(c: GenerationConfig) -> list[str]:
    """설정이 설계서 규칙과 맞는지 검사하고, 문제 목록을 돌려준다(없으면 빈 목록)."""
    problems: list[str] = []
    g = c.groups
    months = set(c.usage_months)

    if not isinstance(c.as_of_date, date):
        problems.append("as_of_date는 날짜(YYYY-MM-DD)여야 합니다")
    if len(c.usage_months) != 12:
        problems.append(f"데이터 기간은 12개월이어야 합니다 (현재 {len(c.usage_months)}개월)")
    if not (1 <= c.invoice_day < c.due_day <= 28):
        problems.append("청구일 < 납부기한이어야 하고, 모든 달에 있는 날짜(1~28일)여야 합니다")

    # 그룹 안의 월별 인원 합계와 월 범위
    for name, by_month, total in (
        ("g2 추가 계약", g.g2_second_added, g.g2_two_contracts - g.g2_second_from_start),
        ("g3 해지", g.g3_termination, g.g3_churned),
        ("g4 신규", g.g4_start, g.g4_new),
    ):
        if sum(by_month.values()) != total:
            problems.append(f"{name}: 월별 인원 합계 {sum(by_month.values())} ≠ {total}")
        outside = sorted(set(by_month) - months)
        if outside:
            problems.append(f"{name}: 데이터 기간 밖의 월 {outside}")
    if c.usage_months and c.usage_months[-1] in g.g3_termination:
        problems.append("g3 해지: 마지막 사용월에 해지하면 기간 중 해지 고객으로 볼 수 없습니다")
    if c.usage_months and c.usage_months[0] in {**g.g4_start, **g.g2_second_added}:
        problems.append("g4 신규·g2 추가 계약: 첫 사용월 시작은 '기간 전부터 유지'와 구분되지 않습니다")

    # 고객·계약 수
    if sum(c.customer_types.values()) != g.total_customers:
        problems.append(f"고객 유형 합계 {sum(c.customer_types.values())} ≠ 고객 수 {g.total_customers}")
    if sum(c.plan_contracts.values()) != g.total_contracts:
        problems.append(f"요금제별 계약 합계 {sum(c.plan_contracts.values())} ≠ 계약 수 {g.total_contracts}")
    if c.expected.customers != g.total_customers:
        problems.append(f"기준값 고객 {c.expected.customers} ≠ 그룹 합계 {g.total_customers}")
    if c.expected.contracts != g.total_contracts:
        problems.append(f"기준값 계약 {c.expected.contracts} ≠ 그룹 합계 {g.total_contracts}")

    # 청구서·청구 상세·사용량 기준값이 그룹 규칙에서 계산한 값과 같은지
    planned = g.planned_monthly_invoices(c.usage_months)
    if planned != c.expected.monthly_invoices:
        problems.append(f"월별 청구서 기준값 {c.expected.monthly_invoices} ≠ 그룹 규칙 계산값 {planned}")
    if sum(planned.values()) != c.expected.invoices:
        problems.append(f"청구서 기준값 {c.expected.invoices} ≠ 그룹 규칙 계산값 {sum(planned.values())}")
    expected_lines = c.expected.invoices * 3 + c.scenario_counts.get(ScenarioCode.DUPLICATE_CHARGE, 0)
    if c.expected.invoice_lines != expected_lines:
        problems.append(f"청구 상세 기준값 {c.expected.invoice_lines} ≠ 청구서×3 + 중복 청구 = {expected_lines}")
    if c.expected.usage_records != c.expected.invoices * 2:
        problems.append(f"사용량 기준값 {c.expected.usage_records} ≠ 청구서×2 = {c.expected.invoices * 2}")

    # 시나리오·이의제기 건수
    missing = sorted(set(ScenarioCode) - {ScenarioCode.NORMAL} - set(c.scenario_counts))
    if missing:
        problems.append(f"주입 건수가 없는 시나리오: {missing}")
    if ScenarioCode.NORMAL in c.scenario_counts:
        problems.append("NORMAL은 주입 시나리오가 아닙니다")
    for scenario, n in c.dispute_counts.items():
        if scenario is not ScenarioCode.NORMAL and n > c.scenario_counts.get(scenario, 0):
            problems.append(f"{scenario} 이의제기 {n}건이 주입 건수보다 많습니다")
    if any(n < 0 for n in [*c.scenario_counts.values(), *c.dispute_counts.values()]):
        problems.append("건수는 0 이상이어야 합니다")
    if c.total_injections >= c.expected.invoices:
        problems.append("주입 건수가 청구서 수보다 많습니다")

    return problems


# ---------------------------------------------------------------------------
# DB 접속 정보 (S5부터 사용)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DatabaseSettings:
    database_url: str
    test_database_url: str


def load_database_settings(env_file: Path = ENV_PATH) -> DatabaseSettings:
    """.env(또는 이미 설정된 환경변수)에서 DB 접속 주소를 읽는다.

    비밀번호가 들어 있으므로 코드에 직접 쓰지 않고 항상 이 함수로 읽는다.
    """
    load_dotenv(env_file, override=False)
    names = ("DATABASE_URL", "TEST_DATABASE_URL")
    missing = [n for n in names if not os.environ.get(n)]
    if missing:
        raise ConfigError(
            f"환경변수 {', '.join(missing)}가 없습니다. "
            f".env.example을 복사해 {env_file}을 만들고 값을 채우세요."
        )
    return DatabaseSettings(
        database_url=os.environ["DATABASE_URL"],
        test_database_url=os.environ["TEST_DATABASE_URL"],
    )


# ---------------------------------------------------------------------------
# 공휴일 (S3-f: 이의제기 접수 가능일 계산)
# ---------------------------------------------------------------------------


def load_holidays(path: Path = HOLIDAYS_CONFIG_PATH, year: int = 2026) -> dict[date, str]:
    """공휴일 설정 파일을 읽어 {날짜: 명칭}으로 돌려준다. 날짜 중복·연도 불일치·빈 명칭이면 ConfigError."""
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    problems: list[str] = []
    holidays: dict[date, str] = {}
    for item in raw.get("holidays", []):
        day, name = item.get("date"), str(item.get("name", "")).strip()
        if not isinstance(day, date):
            problems.append(f"날짜 형식이 아닙니다: {day!r}")
            continue
        if day.year != year:
            problems.append(f"{day}: {year}년 공휴일이 아닙니다")
        if not name:
            problems.append(f"{day}: 명칭이 비어 있습니다")
        if day in holidays:
            problems.append(f"{day}: 날짜가 중복되었습니다")
        holidays[day] = name
    if not holidays:
        problems.append("공휴일이 하나도 없습니다")
    if problems:
        raise ConfigError(f"{Path(path).name} 검증 실패:\n" + "\n".join(f"- {p}" for p in problems))
    return dict(sorted(holidays.items()))

