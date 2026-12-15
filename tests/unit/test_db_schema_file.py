"""S5 — DB 없이 확인할 수 있는 것: SQL 파일·Docker 설정·안전장치·비밀 정보.

DB에 실제로 적재하는 검사는 tests/integration/ (DB가 켜져 있을 때만 실행).
"""

import re

import pytest

from billing_check import codes
from billing_check.config import PROJECT_ROOT
from billing_check.db.connection import UnsafeDatabaseError, check_safe, database_name, psycopg_url
from billing_check.db.loader import LOAD_ORDER
from billing_check.validation.integrity import FOREIGN_KEYS

SCHEMA = (PROJECT_ROOT / "sql" / "01_schema.sql").read_text(encoding="utf-8")
VIEWS = (PROJECT_ROOT / "sql" / "02_views.sql").read_text(encoding="utf-8")
TYPE = r"(VARCHAR\(\d+\)|BIGINT|SMALLINT|DATE|TIMESTAMP|TEXT|JSONB)"


def table_blocks() -> dict[str, str]:
    return {m.group(1): m.group(2) for m in re.finditer(r"CREATE TABLE (\w+) \((.*?)\n\);", SCHEMA, flags=re.DOTALL)}


def sql_columns(block: str) -> list[tuple[str, str]]:
    return re.findall(rf"^\s+(\w+)\s+{TYPE}", block, flags=re.MULTILINE)


def in_list(block: str, column: str) -> set[str]:
    m = re.search(rf"\b{column}\s+VARCHAR\(\d+\)\s+(?:NOT NULL\s+)?CHECK \((?:{column} IS NULL OR )?{column} IN \((.*?)\)\)", block, flags=re.DOTALL)
    assert m, column
    return set(re.findall(r"'([A-Z0-9_]+)'", m.group(1)))


@pytest.fixture(scope="module")
def design_full_types() -> dict[str, list[tuple[str, str]]]:
    text = (PROJECT_ROOT / "docs" / "BILLING_CHECK_데이터설계서.md").read_text(encoding="utf-8")
    section = text[text.index("### 1.2 테이블별 컬럼"): text.index("### 1.3 테이블 간 관계")]
    out = {}
    for block in re.split(r"\n#### ", section)[1:]:
        table = re.match(r"[①-⑬] (\w+)", block).group(1)
        out[table] = re.findall(r"^\| ([a-z_]+) \| ([A-Z]+(?:\(\d+\))?) \|", block, flags=re.MULTILINE)
    return out


class TestSchemaFile:
    def test_thirteen_tables_in_load_order(self):
        assert sorted(table_blocks()) == sorted(LOAD_ORDER)

    def test_columns_and_types_equal_design(self, design_full_types):
        for table, block in table_blocks().items():
            assert sql_columns(block) == design_full_types[table], table

    @pytest.mark.parametrize(
        ("table", "column", "values"),
        [
            ("customers", "customer_type", set(codes.CustomerType)),
            ("customers", "customer_status", set(codes.CustomerStatus)),
            ("plan_rates", "charge_item", set(codes.ChargeItem)),
            ("plan_rates", "unit", set(codes.Unit)),
            ("staff", "role", set(codes.StaffRole)),
            ("contracts", "contract_status", set(codes.ContractStatus)),
            ("usage_records", "usage_type", set(codes.USAGE_ITEMS)),
            ("invoices", "invoice_status", set(codes.InvoiceStatus)),
            ("invoice_lines", "charge_item", set(codes.ChargeItem)),
            ("payments", "payment_method", set(codes.PaymentMethod)),
            ("payments", "payment_status", set(codes.PaymentStatus)),
            ("disputes", "channel", set(codes.DisputeChannel)),
            ("disputes", "dispute_type", set(codes.DisputeType)),
            ("disputes", "dispute_status", set(codes.DisputeStatus)),
            ("detection_results", "rule_code", set(codes.RuleCode)),
            ("detection_results", "finding_type", set(codes.FindingType)),
            ("detection_results", "severity", set(codes.Severity)),
            ("detection_results", "review_status", set(codes.ReviewStatus)),
            ("corrections", "reason_code", set(codes.ReasonCode)),
            ("corrections", "settlement_method", set(codes.SettlementMethod)),
            ("corrections", "correction_status", set(codes.CorrectionStatus)),
            ("status_history", "entity_type", set(codes.EntityType)),
            ("status_history", "to_status", set(codes.DisputeStatus) | set(codes.ReviewStatus) | set(codes.CorrectionStatus)),
            ("status_history", "from_status", set(codes.DisputeStatus) | set(codes.ReviewStatus) | set(codes.CorrectionStatus)),
        ],
    )
    def test_allowed_values_equal_codes(self, table, column, values):
        assert in_list(table_blocks()[table], column) == {str(v) for v in values}

    def test_contract_discount_allowed_values(self):
        assert re.search(r"discount_pct\s+SMALLINT\s+NOT NULL CHECK \(discount_pct IN \(0, 5, 10, 15\)\)", table_blocks()["contracts"])
        assert codes.ALLOWED_DISCOUNT_PCTS == (0, 5, 10, 15)

    def test_intentional_errors_are_not_blocked(self):
        inv, lines = table_blocks()["invoices"], table_blocks()["invoice_lines"]
        # 과소 청구(R04)의 20% 할인 → 청구서 할인율은 허용값 목록이 아니라 범위
        assert "applied_discount_pct BETWEEN 0 AND 100" in inv
        assert not re.search(r"applied_discount_pct IN \(", inv)
        # 중복 청구(R03) → (invoice_id, charge_item) 고유 제약 없음, (invoice_id, line_no)만 고유
        assert not re.search(r"UNIQUE \(invoice_id, charge_item\)", lines)
        assert "UNIQUE (invoice_id, line_no)" in lines

    def test_no_ground_truth_objects(self):
        for text in (SCHEMA, VIEWS):
            assert not re.search(r"\bgt_\w+", text)
            for name in ("scenario_code", "expected_rule", "is_billing_error", "correct_total_amount"):
                assert name not in text

    def test_load_order_puts_parents_first(self):
        position = {t: i for i, t in enumerate(LOAD_ORDER)}
        for child, _col, parent, _key in FOREIGN_KEYS:
            if child != parent:
                assert position[parent] < position[child], (parent, child)

    def test_view_has_no_payment_state_judgement(self):
        assert "v_invoice_overview" in VIEWS
        for word in ("UNPAID", "OVER", "SHORT", "PENDING"):
            assert f"'{word}'" not in VIEWS  # 수납 상태 판정은 S6


class TestSafety:
    @pytest.mark.parametrize("url", ["postgresql+psycopg://u:p@h:5432/billing_check_dev", "postgresql+psycopg://u:p@h:5432/billing_check_test"])
    def test_dev_and_test_names_allowed(self, url):
        check_safe(url)

    @pytest.mark.parametrize("url", ["postgresql+psycopg://u:p@h:5432/billing_check", "postgresql+psycopg://u:p@h:5432/postgres",
                                     "postgresql+psycopg://u:p@h:5432/billing_check_prod"])
    def test_other_names_refused(self, url):
        with pytest.raises(UnsafeDatabaseError):
            check_safe(url)

    def test_target_must_match_name(self):
        with pytest.raises(UnsafeDatabaseError):
            check_safe("postgresql+psycopg://u:p@h:5432/billing_check_dev", "test")

    def test_url_conversion(self):
        url = "postgresql+psycopg://billing:x@127.0.0.1:5432/billing_check_test"
        assert psycopg_url(url) == "postgresql://billing:x@127.0.0.1:5432/billing_check_test"
        assert database_name(url) == "billing_check_test"


class TestSecrets:
    def test_compose_reads_password_from_env_and_binds_locally(self):
        compose = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        assert "POSTGRES_PASSWORD: ${POSTGRES_PASSWORD" in compose
        assert '"127.0.0.1:5434:5432"' in compose  # 5432·5433은 다른 프로젝트 DB가 사용 중
        assert "billing_check_pgdata:/var/lib/postgresql/data" in compose  # Docker 볼륨 (OneDrive 밖)

    def test_env_is_ignored_and_example_has_placeholders(self):
        assert ".env" in (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
        assert example.count("change_me") == 3

    def test_real_password_appears_nowhere_else(self):
        env = PROJECT_ROOT / ".env"
        if not env.exists():
            pytest.skip(".env가 아직 없습니다")
        password = re.search(r"^POSTGRES_PASSWORD=(.+)$", env.read_text(encoding="utf-8"), flags=re.MULTILINE).group(1).strip()
        assert password and password != "change_me"
        skip_dirs = {".venv", "output", ".pytest_cache", ".ruff_cache", "__pycache__"}
        for path in PROJECT_ROOT.rglob("*"):
            if path.is_file() and path.name != ".env" and not skip_dirs & set(path.relative_to(PROJECT_ROOT).parts):
                try:
                    assert password not in path.read_text(encoding="utf-8"), path
                except UnicodeDecodeError:
                    continue


