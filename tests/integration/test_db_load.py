"""S5 통합 테스트 — 테스트용 DB에 실제로 적재하고 확인한다 (완료 기준 2~9).

DB가 꺼져 있으면 conftest가 이유를 표시하고 건너뛴다.
"""

import re
import shutil

import psycopg
import pytest
from psycopg import errors

from billing_check.config import PROJECT_ROOT
from billing_check.db.loader import (
    LOAD_ORDER,
    NotEmptyError,
    compare_round_trip,
    db_column_types,
    db_objects,
    integrity_on_db,
    load_app_data_into_db,
    reset_schema,
    table_counts,
)
from billing_check.generator.quality import load_ground_truth, run_quality_checks
from billing_check.generator.writer import load_approved

EXPECTED_COUNTS = {
    "customers": 100, "plans": 3, "plan_rates": 10, "staff": 5, "contracts": 115, "usage_records": 2500,
    "invoices": 1250, "invoice_lines": 3760, "payments": 1243, "disputes": 15, "detection_results": 0,
    "corrections": 0, "status_history": 15,
}


def design_full_types() -> dict[str, list[tuple[str, str]]]:
    text = (PROJECT_ROOT / "docs" / "BILLING_CHECK_데이터설계서.md").read_text(encoding="utf-8")
    section = text[text.index("### 1.2 테이블별 컬럼"): text.index("### 1.3 테이블 간 관계")]
    out = {}
    for block in re.split(r"\n#### ", section)[1:]:
        table = re.match(r"[①-⑬] (\w+)", block).group(1)
        out[table] = re.findall(r"^\| ([a-z_]+) \| ([A-Z]+(?:\(\d+\))?) \|", block, flags=re.MULTILINE)
    return out


# ---------------------------------------------------------------- 스키마·적재·왕복


def test_columns_and_types_equal_design(loaded_db):
    assert db_column_types(loaded_db) == design_full_types()


def test_only_app_tables_no_ground_truth(loaded_db):
    objects = db_objects(loaded_db)
    assert sorted(objects["tables"]) == sorted(LOAD_ORDER)
    assert objects["views"] == ["v_invoice_overview"]
    assert not [t for t in objects["tables"] if t.startswith("gt_")]
    cols = {c for t in db_column_types(loaded_db).values() for c, _ in t}
    assert not cols & {"scenario_code", "expected_rule", "is_billing_error", "correct_total_amount", "expected_payment_state"}


def test_counts_equal_csv(loaded_db):
    assert table_counts(loaded_db) == EXPECTED_COUNTS


def test_round_trip_equals_approved_files(loaded_db, saved_output):
    rt = compare_round_trip(loaded_db, saved_output / "app_data")
    assert rt.different == []
    approved = load_approved()["tables"]
    for f in output_files_mapping():
        table, key = f
        if table in rt.byte_identical:
            assert rt.export_sha256[table] == approved[key], table  # DB에서 꺼낸 바이트 = 승인 지문
    # 파일 행 순서가 PK 순서가 아닌 표만 '정렬 후 동일'이어야 한다
    assert set(rt.identical_after_pk_sort) <= {"plans", "staff"}


def output_files_mapping() -> list[tuple[str, str]]:
    """앱 표 → 승인 지문 이름 (S3-g 저장 파일과 같은 대응)."""
    return [
        ("customers", "customers"), ("plans", "plans"), ("plan_rates", "plan_rates"), ("contracts", "contracts"),
        ("staff", "staff"), ("usage_records", "final_usage_records"), ("invoices", "final_invoices"),
        ("invoice_lines", "final_invoice_lines"), ("payments", "final_payments"), ("disputes", "disputes"),
        ("status_history", "status_history"),
    ]


def test_s4_checks_pass_on_db_data(loaded_db, saved_output, pipeline_data):
    loaded, integrity = integrity_on_db(loaded_db, pipeline_data.config)
    quality = run_quality_checks(loaded, load_ground_truth(saved_output / "ground_truth"), pipeline_data.config)
    results = integrity + quality
    assert len(results) == 21 and all(r.passed for r in results), [r.code for r in results if not r.passed]


def test_intentional_error_data_is_in_db(loaded_db):
    q = loaded_db.execute
    assert q("""SELECT count(*) FROM invoice_lines l JOIN invoices i USING (invoice_id)
                WHERE l.rate_id = 'R005' AND i.billing_period_start >= DATE '2026-08-01'""").fetchone()[0] == 8  # R01
    assert q("SELECT count(*) FROM invoice_lines WHERE line_no = 4").fetchone()[0] == 10  # R03 중복 줄
    assert q("SELECT count(*) FROM invoices WHERE applied_discount_pct = 20").fetchone()[0] >= 1  # R04
    assert q("""SELECT count(*) FROM (SELECT invoice_id, charge_item FROM invoice_lines
                GROUP BY 1, 2 HAVING count(*) > 1) d""").fetchone()[0] == 10


def test_view_rows(loaded_db):
    assert loaded_db.execute("SELECT count(*) FROM v_invoice_overview").fetchone()[0] == 1250


# ---------------------------------------------------------------- DB가 막아야 하는 데이터


REJECTED = [
    ("FK: 없는 청구서", errors.ForeignKeyViolation,
     ["INSERT INTO payments VALUES ('PAYX', 'INV-209912-99999', DATE '2026-06-10', 1000, 'CARD', 'SUCCESS')"]),
    ("음수 결제 금액", errors.CheckViolation,
     ["INSERT INTO payments VALUES ('PAYX', 'INV-202511-00001', DATE '2026-06-10', -1, 'CARD', 'SUCCESS')"]),
    ("허용되지 않은 상태 코드", errors.CheckViolation,
     ["UPDATE payments SET payment_status = 'LOST' WHERE payment_id = 'PAY0000001'"]),
    ("같은 계약·월 청구서 2건", errors.UniqueViolation,
     ["""INSERT INTO invoices SELECT 'INV-DUP', contract_id, billing_period_start, billing_period_end, invoice_date, due_date,
         base_fee_amount, usage_fee_amount, subtotal_amount, applied_discount_pct, discount_amount, supply_amount,
         vat_amount, total_amount, invoice_status, issued_at FROM invoices WHERE invoice_id = 'INV-202511-00001'"""]),
    ("같은 계약·유형·월 사용량 2행", errors.UniqueViolation,
     ["""INSERT INTO usage_records SELECT 'UX', contract_id, usage_type, usage_period_start, usage_period_end, quantity,
         collected_at FROM usage_records WHERE usage_id = 'U000001'"""]),
    ("줄 금액 산식 위반", errors.CheckViolation,
     ["UPDATE invoice_lines SET line_amount = line_amount + 1 WHERE line_id = 'IL0000001'"]),
    ("부가세 산식 위반", errors.CheckViolation,
     ["UPDATE invoices SET vat_amount = vat_amount + 1, total_amount = total_amount + 1 WHERE invoice_id = 'INV-202511-00001'"]),
    ("계약 할인율 허용값 위반(20%)", errors.CheckViolation,
     ["UPDATE contracts SET discount_pct = 20 WHERE contract_id = 'CT00001'"]),
    ("요율 기간 겹침", errors.ExclusionViolation,
     ["UPDATE plan_rates SET effective_to = NULL WHERE rate_id = 'R005'"]),
    ("승인자 = 요청자", errors.CheckViolation, [
        """INSERT INTO detection_results VALUES ('DETX', 'RUN-X', 'R01', 'INV-202608-00055', NULL, 'RATE_MISMATCH', 'ERROR',
           '3', '4', 84424, '{}'::jsonb, TIMESTAMP '2026-11-20 09:00:00', 'OPEN')""",
        """INSERT INTO corrections VALUES ('CORX', 'INV-202608-00055', NULL, 'DETX', 428595, 42859, 471454, 351846, 35184,
           387030, -84424, 'RATE_ERROR', 'x', 'NEXT_INVOICE_CREDIT', 'APPROVED', 'S01', TIMESTAMP '2026-11-20 10:00:00',
           'S01', TIMESTAMP '2026-11-20 11:00:00')""",
    ]),
    ("한 청구서에 '요청' 정정 2건", errors.UniqueViolation, [
        """INSERT INTO detection_results VALUES ('DETX', 'RUN-X', 'R01', 'INV-202608-00055', NULL, 'RATE_MISMATCH', 'ERROR',
           '3', '4', 84424, '{}'::jsonb, TIMESTAMP '2026-11-20 09:00:00', 'OPEN')""",
        """INSERT INTO corrections VALUES ('CORX1', 'INV-202608-00055', NULL, 'DETX', 428595, 42859, 471454, 351846, 35184,
           387030, -84424, 'RATE_ERROR', 'x', 'NEXT_INVOICE_CREDIT', 'REQUESTED', 'S01', TIMESTAMP '2026-11-20 10:00:00', NULL, NULL)""",
        """INSERT INTO corrections VALUES ('CORX2', 'INV-202608-00055', NULL, 'DETX', 428595, 42859, 471454, 351846, 35184,
           387030, -84424, 'RATE_ERROR', 'x', 'NEXT_INVOICE_CREDIT', 'REQUESTED', 'S02', TIMESTAMP '2026-11-20 10:05:00', NULL, NULL)""",
    ]),
]


@pytest.mark.parametrize(("name", "error", "statements"), REJECTED, ids=[r[0] for r in REJECTED])
def test_db_rejects_invalid_data(loaded_db, name, error, statements):
    before = table_counts(loaded_db)
    # 앞 문장은 준비, 마지막 문장이 거부되어야 한다
    with pytest.raises(error), loaded_db.transaction():
        for sql in statements:
            loaded_db.execute(sql)
    assert table_counts(loaded_db) == before  # 거부되면 아무것도 남지 않는다


def test_duplicate_item_line_is_allowed(loaded_db):
    # 중복 청구(R03) 재현을 위해 같은 항목 2줄은 허용되어야 한다 (설계서 P8)
    with loaded_db.transaction(force_rollback=True):
        loaded_db.execute("""INSERT INTO invoice_lines SELECT 'ILX', invoice_id, 9, charge_item, rate_id, billed_qty,
                             applied_included_qty, billable_qty, applied_unit_price, line_amount
                             FROM invoice_lines WHERE line_id = 'IL0000002'""")
        n = loaded_db.execute("SELECT count(*) FROM invoice_lines WHERE invoice_id = 'INV-202511-00001' AND charge_item = 'API_CALL'").fetchone()[0]
        assert n == 2


# ---------------------------------------------------------------- 재현성·원자성 (마지막에 실행: DB를 다시 만든다)


def test_load_into_non_empty_db_is_refused(loaded_db, saved_output):
    with pytest.raises(NotEmptyError):
        load_app_data_into_db(loaded_db, saved_output / "app_data")


def test_failed_load_leaves_nothing(loaded_db, saved_output, tmp_path):
    broken = tmp_path / "app_data"
    shutil.copytree(saved_output / "app_data", broken)
    lines = (broken / "payments.csv").read_text(encoding="utf-8").split("\n")
    lines[1] = lines[1].replace("INV-", "INV-X", 1)  # 없는 청구서를 가리키는 결제 1건
    (broken / "payments.csv").write_text("\n".join(lines), encoding="utf-8", newline="\n")
    reset_schema(loaded_db)
    with pytest.raises(psycopg.Error):
        load_app_data_into_db(loaded_db, broken)
    assert not any(table_counts(loaded_db).values())  # 한 트랜잭션 → 앞 표들도 모두 되돌려짐
    load_app_data_into_db(loaded_db, saved_output / "app_data")  # 다음 테스트를 위해 원래대로


def test_reset_and_load_twice_gives_same_db(loaded_db, saved_output):
    first = compare_round_trip(loaded_db, saved_output / "app_data").export_sha256
    reset_schema(loaded_db)
    load_app_data_into_db(loaded_db, saved_output / "app_data")
    assert compare_round_trip(loaded_db, saved_output / "app_data").export_sha256 == first


# ---------------------------------------------------------------- S6: DB에서 읽은 데이터로 대사


def test_reconcile_on_db_equals_files(loaded_db, saved_output, pipeline_data):
    from billing_check.db.loader import export_app_frames
    from billing_check.reconciliation.payment_status import reconcile, state_counts
    from billing_check.validation.loading import load_app_data, load_app_frames

    as_of = pipeline_data.config.as_of_date
    from_db = load_app_frames(export_app_frames(loaded_db)).tables
    from_file = load_app_data(saved_output / "app_data").tables
    db_result = reconcile(from_db["invoices"], from_db["payments"], as_of)
    file_result = reconcile(from_file["invoices"], from_file["payments"], as_of)
    import pandas as pd

    pd.testing.assert_frame_equal(db_result, file_result)
    assert state_counts(db_result) == {"PAID": 1176, "PENDING": 46, "UNPAID": 16, "SHORT": 6, "OVER": 6}
    assert table_counts(loaded_db) == EXPECTED_COUNTS  # 대사는 DB를 바꾸지 않는다
