"""정답 데이터와 업무 로직의 분리 (설계서 1.3 금지된 의존, 승인 조건 4, S3-e 검토 의견 2).

정답(Ground Truth)은 생성기가 만들고 평가 모듈만 읽는다. 대사·탐지·이의제기·정정·DB·대시보드 코드가
정답을 입력이나 조건으로 쓰면 "정답을 보고 답을 맞히는" 구조가 되므로 코드 수준에서 막는다.

- 지금은 업무 모듈(S6 이후)이 아직 없으므로, 이 검사는 앞으로 추가되는 모든 파일에 자동으로 적용된다.
- 검사 함수 자체가 위반을 제대로 찾는지도 가짜 코드로 확인한다(검사가 항상 통과만 하는 버그 방지).
"""

import ast
import re
from pathlib import Path

import pytest

SRC = Path(__file__).parents[2] / "src" / "billing_check"
DASHBOARD = Path(__file__).parents[2] / "dashboard"

# 정답을 만들거나 읽어도 되는 곳 + 정의만 있는 곳
ALLOWED = {"generator", "evaluation"}
DEFINITION_FILES = {"codes.py", "config.py"}  # 코드값·경로 정의. 생성 설정을 읽는 config.py도 포함

FORBIDDEN_IMPORTS = ("billing_check.generator", "billing_check.evaluation")
FORBIDDEN_NAMES = (
    "ground_truth", "GROUND_TRUTH_DIR", "gt_invoice_labels", "gt_injections",
    "expected_payment_state", "expected_rule", "ScenarioCode", "SCENARIO_EXPECTED_RULE",
    "is_billing_error", "is_payment_error", "correct_total_amount",
    # S3-f: 이의제기 기대 결론 정답 표
    "gt_dispute_expectations", "expected_conclusion", "expected_correction_amount", "expected_refund_amount",
)


def violations(source: str) -> list[str]:
    """파이썬 코드에서 금지된 import와 정답 관련 이름·문자열을 찾는다."""
    found = []
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found += [f"import {a.name}" for a in node.names if a.name.startswith(FORBIDDEN_IMPORTS)]
        elif isinstance(node, ast.ImportFrom) and node.module and node.module.startswith(FORBIDDEN_IMPORTS):
            found.append(f"from {node.module} import ...")
        elif isinstance(node, ast.ImportFrom):
            found += [f"import {a.name}" for a in node.names if a.name in FORBIDDEN_NAMES]
        elif isinstance(node, ast.Name | ast.Attribute):
            name = node.id if isinstance(node, ast.Name) else node.attr
            if name in FORBIDDEN_NAMES:
                found.append(f"이름 {name}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            found += [f"문자열 '{n}'" for n in FORBIDDEN_NAMES if n in node.value]
    return found


def business_files() -> list[Path]:
    files = [p for p in SRC.rglob("*.py") if p.relative_to(SRC).parts[0] not in ALLOWED and p.name not in DEFINITION_FILES]
    if DASHBOARD.exists():
        files += list(DASHBOARD.rglob("*.py"))
    return files


@pytest.mark.parametrize("path", business_files(), ids=lambda p: str(p.relative_to(SRC.parents[1])))
def test_business_code_does_not_touch_ground_truth(path):
    assert violations(path.read_text(encoding="utf-8")) == []


class TestCheckerCatchesViolations:
    @pytest.mark.parametrize(
        "code",
        [
            "from billing_check.generator.payments import generate_payments",
            "import billing_check.evaluation.scorer",
            "from billing_check.codes import ScenarioCode",
            "state = labels['expected_payment_state']",
            "path = config.GROUND_TRUTH_DIR / 'x.csv'",
            "df = pd.read_csv('output/ground_truth/gt_invoice_labels.csv')",
            "if row.is_payment_error: pass",
            "exp = pd.read_csv(path / 'gt_dispute_expectations.csv')",
            "if row.expected_conclusion == 'CORRECTION_REQUIRED': pass",
            "amount = expected['expected_correction_amount']",
            "refund = r.expected_refund_amount",
        ],
    )
    def test_detects(self, code):
        assert violations(code) != []

    def test_allows_normal_business_code(self):
        code = (
            "from billing_check.codes import PaymentState, PaymentStatus\n"
            "def reconcile(invoices, payments, as_of_date):\n"
            "    ok = payments[payments['payment_status'] == PaymentStatus.SUCCESS]\n"
            "    return ok.groupby('invoice_id')['payment_amount'].sum()\n"
        )
        assert violations(code) == []


# ---------------------------------------------------------------------------
# 원본 보존 (T21, S10 결정 G8): 원본 표를 고치거나 지우는 SQL이 코드에 없어야 한다
# ---------------------------------------------------------------------------


SCRIPTS = Path(__file__).parents[2] / "scripts"
ORIGINAL_TABLES = ("invoices", "invoice_lines", "payments")
WRITE_SQL = re.compile(
    r"\b(?:UPDATE\s+(?:ONLY\s+)?|DELETE\s+FROM\s+(?:ONLY\s+)?|TRUNCATE\s+(?:TABLE\s+)?(?:ONLY\s+)?)"
    r"(?:public\.)?(" + "|".join(ORIGINAL_TABLES) + r")\b", re.IGNORECASE)


def original_writes(source: str) -> list[str]:
    """코드 안 문자열에서 원본 표를 UPDATE·DELETE·TRUNCATE하는 SQL을 찾는다."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            found += [m.group(0) for m in WRITE_SQL.finditer(node.value)]
    return found


def sql_files() -> list[Path]:
    files = [p for p in SRC.rglob("*.py") if p.relative_to(SRC).parts[0] != "generator"]  # 생성기는 DB를 쓰지 않음
    files += list(SCRIPTS.glob("*.py"))
    if DASHBOARD.exists():
        files += list(DASHBOARD.rglob("*.py"))
    return files


@pytest.mark.parametrize("path", sql_files(), ids=lambda p: str(p.relative_to(SRC.parents[1])))
def test_no_sql_changes_original_tables(path):
    assert original_writes(path.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize("bad", [
    'conn.execute("UPDATE invoices SET total_amount = 0")',
    'conn.execute("update public.invoice_lines set line_amount = 1")',
    'conn.execute("DELETE FROM payments WHERE payment_id = %s", (x,))',
    'sql = """\n  delete   from\n invoices"""',
    'conn.execute("TRUNCATE TABLE payments")',
])
def test_original_write_check_finds_violations(bad):
    assert original_writes(bad)


def test_original_write_check_allows_other_tables():
    ok = ('conn.execute("UPDATE corrections SET correction_status = %s")\n'
          'conn.execute("UPDATE disputes SET dispute_status = %s")\n'
          'conn.execute("SELECT total_amount FROM invoices")\n'
          'conn.execute("UPDATE detection_results SET review_status = %s")')
    assert original_writes(ok) == []
