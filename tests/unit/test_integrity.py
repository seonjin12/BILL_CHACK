"""S4 무결성 검사 (validation/) — 정상 데이터는 모두 통과, 일부러 망가뜨린 데이터는 해당 검사가 실패.

망가뜨린 데이터 테스트는 '실패해야 하는 검사의 정확한 집합'을 적는다. 데이터 하나를 바꾸면 관련 검사가
연쇄로 걸리는 경우가 있어(예: 청구서 삭제 → 청구 상세 FK, 건수), 그 연쇄까지 의도대로인지 확인한다.
"""

import copy
import dataclasses
from datetime import date, datetime, timedelta

import pandas as pd
import pytest

from billing_check.validation.integrity import IntegrityContext, run_integrity_checks
from billing_check.validation.loading import (
    TABLE_SCHEMAS,
    VIOLATION_COLUMNS,
    LoadedData,
    load_app_data,
    load_app_frames,
    parse_text_table,
)

SQL_KIND = {"VARCHAR": "str", "TEXT": "str", "JSONB": "str", "BIGINT": "int", "SMALLINT": "int", "DATE": "date", "TIMESTAMP": "datetime"}


@pytest.fixture(scope="module")
def ctx(pipeline_data):
    return IntegrityContext.from_config(pipeline_data.config)


@pytest.fixture(scope="module")
def clean(saved_output):
    """저장된 파일에서 읽은 앱 데이터 (타입이 맞춰진 표)."""
    return load_app_data(saved_output / "app_data")


def failing(tables: dict, ctx) -> dict[str, pd.DataFrame]:
    """검사를 돌려 실패한 검사 코드 → 위반 표."""
    data = LoadedData(tables, pd.DataFrame(columns=VIOLATION_COLUMNS))
    return {r.code: r.violations for r in run_integrity_checks(data, ctx) if not r.passed}


@pytest.fixture
def tables(clean):
    """고쳐 볼 수 있는 사본."""
    return copy.deepcopy(clean.tables)


def row(df: pd.DataFrame, col: str, value) -> int:
    return df.index[df[col] == value][0]


# ---------------------------------------------------------------------------
# 스키마와 정상 데이터
# ---------------------------------------------------------------------------


class TestSchemaAndCleanData:
    def test_schema_matches_design_step1(self, design_schema):
        # 코드에 정한 컬럼·타입 = 설계서 STEP 1 표
        assert sorted(design_schema) == sorted(TABLE_SCHEMAS)
        for table, cols in TABLE_SCHEMAS.items():
            assert [(c, k) for c, k in cols] == [(c, SQL_KIND[t]) for c, t in design_schema[table]], table

    def test_saved_files_pass_every_check(self, clean, ctx):
        assert clean.format_violations.empty
        results = run_integrity_checks(clean, ctx)
        assert [r.code for r in results] == ["T00", "T22-a", "T01", "T02", "T03", "T04", "T05", "T06", "T07",
                                             "T08", "T09", "T10", "T11", "T12", "T13", "T20"]
        assert all(r.passed for r in results), {r.code: r.violations.head() for r in results if not r.passed}

    def test_in_memory_frames_pass_too(self, pipeline_data, ctx):
        # 저장 전(메모리) 표에도 같은 검사 — 파일과 결과가 같다
        from billing_check.generator.writer import output_files

        frames = {f.path.split("/")[1][:-4]: f.frame for f in output_files(pipeline_data) if f.path.startswith("app_data/")}
        assert all(r.passed for r in run_integrity_checks(load_app_frames(frames), ctx))

    def test_types(self, clean):
        inv = clean.tables["invoices"]
        assert isinstance(inv.at[0, "invoice_date"], date) and isinstance(inv.at[0, "issued_at"], datetime)
        assert str(inv["total_amount"].dtype) == "Int64"


# ---------------------------------------------------------------------------
# T00 형식 · T22-a 설계 외 표
# ---------------------------------------------------------------------------


class TestFormat:
    @pytest.mark.parametrize(
        ("column", "bad"),
        [("total_amount", "12a"), ("total_amount", "1.5"), ("invoice_date", "2026-13-01"), ("invoice_date", "2026/06/05"),
         ("issued_at", "2026-06-05T09:00:00")],
    )
    def test_bad_values_reported(self, clean, column, bad):
        from billing_check.fingerprint import canonical_csv

        text = pd.read_csv(__import__("io").BytesIO(canonical_csv(clean.tables["invoices"])), dtype=str, keep_default_na=False)
        text.loc[3, column] = bad
        _, violations = parse_text_table("invoices", text)
        assert len(violations) == 1 and violations[0]["column"] == column and violations[0]["row_id"] == text.loc[3, "invoice_id"]

    def test_wrong_columns_reported(self, clean):
        text = pd.DataFrame({"invoice_id": ["X"], "scenario_code": ["NORMAL"]})  # 정답 컬럼이 섞인 경우
        _, violations = parse_text_table("invoices", text)
        assert violations and violations[0]["check"] == "T00"

    def test_format_failure_stops_other_checks(self, clean, ctx):
        bad = LoadedData(clean.tables, pd.DataFrame([{"check": "T00", "table": "invoices", "row_id": "X", "column": "c", "value": "v", "message": "m"}]))
        codes = [r.code for r in run_integrity_checks(bad, ctx)]
        assert codes == ["T00", "T22-a"]  # 형식이 깨지면 나머지 검사는 돌리지 않는다

    def test_extra_table_reported(self, pipeline_data):
        from billing_check.generator.writer import output_files

        frames = {f.path.split("/")[1][:-4]: f.frame for f in output_files(pipeline_data) if f.path.startswith("app_data/")}
        frames["gt_invoice_labels"] = pipeline_data.disputes.gt_invoice_labels  # 정답 표가 앱 데이터에 섞임
        loaded = load_app_frames(frames)
        assert set(loaded.format_violations["check"]) == {"T22-a"}

    def test_missing_file_reported(self, saved_output, tmp_path):
        import shutil

        folder = tmp_path / "app_data"
        shutil.copytree(saved_output / "app_data", folder)
        (folder / "payments.csv").unlink()
        loaded = load_app_data(folder)
        assert list(loaded.format_violations["table"]) == ["payments"]


# ---------------------------------------------------------------------------
# T01 ~ T20 — 망가뜨린 데이터
# ---------------------------------------------------------------------------


class TestBrokenData:
    def test_t01_duplicate_and_empty_pk(self, tables, ctx):
        c = tables["customers"]
        c.loc[1, "customer_id"] = c.loc[0, "customer_id"]  # C0002 → C0001
        f = failing(tables, ctx)
        assert "T01" in f and "C0001" in set(f["T01"]["row_id"])

    def test_t01_empty_pk(self, tables, ctx):
        tables["staff"].loc[1, "staff_id"] = None
        f = failing(tables, ctx)
        assert "T01" in f and (f["T01"]["table"] == "staff").any()

    def test_t02_duplicate_usage_key(self, tables, ctx):
        u = tables["usage_records"]
        u.loc[1, "usage_type"] = u.loc[0, "usage_type"]  # 같은 계약·월에 API 사용량이 2행
        f = failing(tables, ctx)
        assert set(f) == {"T02"} and set(f["T02"]["row_id"]) == {u.loc[0, "usage_id"], u.loc[1, "usage_id"]}

    def test_t03_duplicate_invoice(self, tables, ctx):
        inv = tables["invoices"]
        i = row(inv, "invoice_id", "INV-202606-00001")
        inv.loc[i, ["billing_period_start", "billing_period_end"]] = [date(2026, 5, 1), date(2026, 5, 31)]  # 6월분을 5월분으로
        f = failing(tables, ctx)
        assert set(f) == {"T03", "T09", "T20"}  # 5월 2건·6월 0건 → 월별 청구서 1건 위반, 월별 건수 위반
        assert "INV-202606-00001" in set(f["T03"]["row_id"])

    def test_t04_orphan_foreign_keys(self, tables, ctx):
        tables["payments"].loc[0, "invoice_id"] = "INV-209912-99999"
        tables["disputes"].loc[0, "assigned_staff_id"] = "S99"
        f = failing(tables, ctx)
        assert set(f) == {"T04"}
        assert set(zip(f["T04"]["table"], f["T04"]["column"])) == {("payments", "invoice_id"), ("disputes", "assigned_staff_id")}

    def test_t05_history_target(self, tables, ctx):
        h = tables["status_history"]
        h.loc[0, "entity_id"] = "DSP99999"
        h.loc[1, "entity_type"] = "UNKNOWN"
        f = failing(tables, ctx)
        assert set(f) == {"T05"} and len(f["T05"]) == 2

    def test_t06_correction_points_to_other_invoice(self, tables, ctx):
        d = tables["disputes"]
        other_invoice = d.loc[1, "invoice_id"]
        tables["corrections"] = pd.concat([tables["corrections"], pd.DataFrame([{
            "correction_id": "COR00001", "invoice_id": other_invoice, "dispute_id": d.loc[0, "dispute_id"], "detection_id": None,
            "before_supply_amount": 1, "before_vat_amount": 0, "before_total_amount": 1, "after_supply_amount": 0,
            "after_vat_amount": 0, "after_total_amount": 0, "correction_amount": -1, "reason_code": "RATE_ERROR",
            "reason_detail": "x", "settlement_method": "NEXT_INVOICE_CREDIT", "correction_status": "REQUESTED",
            "requested_by": "S01", "requested_at": datetime(2026, 11, 20, 10), "approved_by": None, "processed_at": None,
        }])], ignore_index=True)
        f = failing(tables, ctx)
        assert set(f) == {"T06"} and list(f["T06"]["row_id"]) == ["COR00001"]

    def test_t07_terminated_contract_marked_active(self, tables, ctx):
        c = tables["contracts"]
        i = c.index[c["contract_status"] == "TERMINATED"][0]
        c.loc[i, "contract_status"] = "ACTIVE"
        f = failing(tables, ctx)
        assert set(f) == {"T07"}
        assert set(f["T07"]["table"]) == {"contracts", "customers"}  # 계약 상태 + 해지 고객의 활성 계약

    def test_t08_invoice_outside_contract(self, tables, ctx):
        c = tables["contracts"]
        i = row(c, "contract_id", "CT00001")
        c.loc[i, "contract_start_date"] = date(2026, 6, 1)  # 5월분 청구서·사용량이 계약 전이 됨
        f = failing(tables, ctx)
        assert set(f) == {"T08", "T10"}
        assert "INV-202605-00001" in set(f["T08"]["row_id"])

    def test_t09_missing_invoice(self, tables, ctx):
        inv = tables["invoices"]
        missing = inv.loc[5, "invoice_id"]
        tables["invoices"] = inv.drop(index=5).reset_index(drop=True)
        f = failing(tables, ctx)
        assert {"T09", "T20"} <= set(f) <= {"T04", "T09", "T20"}  # 청구 상세·결제가 없는 청구서를 가리키면 T04도
        assert missing.split("-")[1][:4] == "2025"

    def test_t10_usage_period_not_whole_month(self, tables, ctx):
        u = tables["usage_records"]
        u.loc[0, "usage_period_end"] = date(2026, 5, 15)
        f = failing(tables, ctx)
        assert set(f) == {"T10"} and list(f["T10"]["row_id"]) == [u.loc[0, "usage_id"]]

    def test_t11_overlapping_rates(self, tables, ctx):
        r = tables["plan_rates"]
        r.loc[row(r, "rate_id", "R005"), "effective_to"] = None  # 8월부터 R005·R006 겹침
        f = failing(tables, ctx)
        assert set(f) == {"T11"} and len(f["T11"]) == 3  # 8·9·10월

    def test_t11_gap_in_rates(self, tables, ctx):
        r = tables["plan_rates"]
        r.loc[row(r, "rate_id", "R006"), "effective_from"] = date(2026, 9, 1)  # 8월 요율 없음
        f = failing(tables, ctx)
        assert set(f) == {"T11"} and len(f["T11"]) == 1

    def test_t12_date_order(self, tables, ctx):
        p, inv = tables["payments"], tables["invoices"]
        iid = p.loc[0, "invoice_id"]
        p.loc[0, "payment_date"] = inv.loc[row(inv, "invoice_id", iid), "invoice_date"] - timedelta(days=1)
        inv.loc[3, "due_date"] = inv.loc[3, "invoice_date"]
        f = failing(tables, ctx)
        assert set(f) == {"T12"}
        assert set(f["T12"]["table"]) == {"payments", "invoices"}

    def test_t12_due_date_after_as_of_is_allowed(self, clean, ctx):
        # 10월분 납부기한(11-25)은 기준일(11-20) 뒤가 정상 — T12 예외
        inv = clean.tables["invoices"]
        assert (inv["due_date"] > ctx.as_of_date).sum() == 107

    def test_t13_header_and_line(self, tables, ctx):
        inv, ln = tables["invoices"], tables["invoice_lines"]
        inv.loc[0, "total_amount"] += 1
        ln.loc[10, "line_amount"] += 1
        f = failing(tables, ctx)
        assert set(f) == {"T13"}
        assert inv.loc[0, "invoice_id"] in set(f["T13"]["row_id"]) and ln.loc[10, "line_id"] in set(f["T13"]["row_id"])

    def test_t20_scale(self, clean, ctx):
        wrong = dataclasses.replace(ctx, expected_counts={**ctx.expected_counts, "customers": 101})
        f = failing(copy.deepcopy(clean.tables), wrong)
        assert set(f) == {"T20"} and list(f["T20"]["table"]) == ["customers"]


class TestDetectionScenariosAreNotIntegrityViolations:
    def test_intentional_billing_errors_pass_integrity(self, clean, pipeline_data):
        # 구 요율·사용량 오류·중복 줄·할인 오적용이 들어 있어도 무결성은 통과해야 한다 — 그건 탐지(S7)의 일
        lines = clean.tables["invoice_lines"]
        assert (lines["rate_id"] == "R005").sum() > 0
        assert (lines["line_no"] == 4).sum() == 10
        assert all(r.passed for r in run_integrity_checks(clean, IntegrityContext.from_config(pipeline_data.config)))
