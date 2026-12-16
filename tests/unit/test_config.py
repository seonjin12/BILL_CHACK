"""generation.toml 설정이 데이터 설계서 v1.0(A안)과 같은지, 잘못된 설정을 잡아내는지 확인한다."""

import dataclasses
from datetime import date

import pytest

from billing_check.codes import CustomerType, PlanId, ScenarioCode
from billing_check.config import (
    ConfigError,
    load_database_settings,
    load_generation_config,
    month_range,
    validate_generation_config,
)


@pytest.fixture(scope="module")
def config():
    return load_generation_config()


class TestSettingsMatchDesign:
    def test_seed_and_dates(self, config):
        assert config.master_seed == 20261120
        assert config.as_of_date == date(2026, 11, 20)
        assert config.usage_months == ("2025-11", "2025-12", *[f"2026-{m:02d}" for m in range(1, 11)])  # 12개월
        assert (config.invoice_day, config.due_day) == (5, 25)

    def test_customer_groups(self, config):
        g = config.groups
        assert (g.g1_single, g.g2_two_contracts, g.g3_churned, g.g4_new) == (67, 15, 8, 10)
        assert g.total_customers == 100
        assert g.total_contracts == 115

    def test_monthly_invoices_from_group_rules(self, config):
        # 설계서 5.1.1 ④ 표: 그룹 규칙에서 계산한 값이 기준값과 같아야 한다
        planned = config.groups.planned_monthly_invoices(config.usage_months)
        assert list(planned.values()) == [100, 101, 102, 103, 103, 104, 104, 106, 106, 107, 107, 107]
        assert sum(planned.values()) == 1250

    def test_expected_counts(self, config):
        e = config.expected
        assert (e.customers, e.contracts, e.invoices, e.invoice_lines, e.usage_records) == (
            100, 115, 1250, 3760, 2500,
        )

    def test_type_and_plan_distribution(self, config):
        assert config.customer_types == {CustomerType.ENTERPRISE: 15, CustomerType.SMB: 55, CustomerType.STARTUP: 30}
        assert config.plan_contracts == {PlanId.BASIC: 57, PlanId.STANDARD: 40, PlanId.PREMIUM: 18}

    def test_scenario_counts(self, config):
        # 설계서 4.9: 78건 / 1,250건 = 6.24% (테스트용 주입 비율)
        assert config.total_injections == 78
        assert round(config.total_injections / config.expected.invoices * 100, 2) == 6.24
        assert config.scenario_counts[ScenarioCode.RATE_ERROR] == 8
        assert config.scenario_counts[ScenarioCode.UNPAID] == 16

    def test_dispute_counts(self, config):
        # 설계서 5.6: 합계 15건, 과소 청구·미결제는 이의제기 없음
        assert sum(config.dispute_counts.values()) == 15
        assert config.dispute_counts[ScenarioCode.UNDER_BILLING] == 0
        assert config.dispute_counts[ScenarioCode.UNPAID] == 0


class TestValidationCatchesMistakes:
    """설정을 일부러 틀리게 바꿨을 때 검증이 실패하는지 확인한다.
    검증 함수가 '항상 통과'만 하는 버그를 막기 위한 테스트다."""

    def test_valid_config_has_no_problems(self, config):
        assert validate_generation_config(config) == []

    def test_group_month_sum_mismatch(self, config):
        groups = dataclasses.replace(config.groups, g3_termination={"2026-06": 2, "2026-07": 2})
        problems = validate_generation_config(dataclasses.replace(config, groups=groups))
        assert any("g3 해지" in p for p in problems)

    def test_month_outside_period(self, config):
        groups = dataclasses.replace(
            config.groups, g4_start={"2026-06": 2, "2026-07": 2, "2026-08": 2, "2026-09": 2, "2026-11": 2}
        )
        problems = validate_generation_config(dataclasses.replace(config, groups=groups))
        assert any("기간 밖" in p for p in problems)

    def test_plan_total_mismatch(self, config):
        plans = {**config.plan_contracts, PlanId.BASIC: 50}
        problems = validate_generation_config(dataclasses.replace(config, plan_contracts=plans))
        assert any("요금제별 계약 합계" in p for p in problems)

    def test_expected_invoices_mismatch(self, config):
        expected = dataclasses.replace(config.expected, invoices=630)
        problems = validate_generation_config(dataclasses.replace(config, expected=expected))
        assert any("청구서 기준값" in p for p in problems)

    def test_more_disputes_than_injections(self, config):
        disputes = {**config.dispute_counts, ScenarioCode.DUPLICATE_CHARGE: 11}
        problems = validate_generation_config(dataclasses.replace(config, dispute_counts=disputes))
        assert any("이의제기" in p for p in problems)

    def test_loader_raises_config_error(self, tmp_path):
        broken = tmp_path / "broken.toml"
        broken.write_text('[general]\nmaster_seed = 1\n', encoding="utf-8")
        with pytest.raises(ConfigError):
            load_generation_config(broken)

    def test_unknown_code_value_is_rejected(self, tmp_path):
        from billing_check.config import GENERATION_CONFIG_PATH

        text = GENERATION_CONFIG_PATH.read_text(encoding="utf-8").replace("PREMIUM = 18", "PREMEUM = 18")
        typo = tmp_path / "typo.toml"
        typo.write_text(text, encoding="utf-8")
        with pytest.raises(ConfigError, match="코드값"):
            load_generation_config(typo)


def test_month_range_crosses_year():
    assert month_range("2026-11", "2027-02") == ("2026-11", "2026-12", "2027-01", "2027-02")


@pytest.fixture
def clean_db_env(monkeypatch):
    """DB 환경변수를 비운 상태로 테스트하고, 끝나면 원래대로 되돌린다.

    setenv를 먼저 해 두면 monkeypatch가 '원래 상태'를 기억한다. 그래서 테스트 중에
    load_dotenv가 새로 넣은 값도 테스트가 끝나면 지워져 다른 테스트에 섞이지 않는다.
    """
    for name in ("DATABASE_URL", "TEST_DATABASE_URL"):
        monkeypatch.setenv(name, "placeholder")
        monkeypatch.delenv(name)


class TestDatabaseSettings:
    def test_missing_env_gives_clear_error(self, tmp_path, clean_db_env):
        with pytest.raises(ConfigError, match=".env.example"):
            load_database_settings(tmp_path / "없는파일.env")

    def test_reads_env_file(self, tmp_path, clean_db_env):
        env = tmp_path / ".env"
        env.write_text(
            "DATABASE_URL=postgresql+psycopg://u:p@localhost:5432/dev\n"
            "TEST_DATABASE_URL=postgresql+psycopg://u:p@localhost:5432/test\n",
            encoding="utf-8",
        )
        settings = load_database_settings(env)
        assert settings.database_url.endswith("/dev")
        assert settings.test_database_url.endswith("/test")
