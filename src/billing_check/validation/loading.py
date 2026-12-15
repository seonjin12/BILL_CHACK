"""앱 데이터 CSV를 정해진 형식으로 읽는다 (S4 결정 V5).

- 표마다 컬럼 이름·순서·타입을 고정한다(설계서 STEP 1과 같아야 하며, 테스트로 대조한다).
- 타입: str(VARCHAR·TEXT·JSONB) / int(BIGINT·SMALLINT) / date(DATE) / datetime(TIMESTAMP)
- 빈칸은 빈 값(None). 타입에 맞지 않는 값은 '형식 위반'으로 모아 보고하고 그 칸은 빈 값으로 둔다.
- 메모리의 표(생성기 결과)도 같은 CSV 형식으로 바꾼 뒤 같은 방식으로 읽는다 → 파일과 메모리에 같은 검사.
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

import pandas as pd

from billing_check.fingerprint import canonical_csv

S, I, D, T = "str", "int", "date", "datetime"

TABLE_SCHEMAS: dict[str, list[tuple[str, str]]] = {
    "customers": [("customer_id", S), ("customer_name", S), ("customer_type", S), ("signup_date", D), ("customer_status", S)],
    "plans": [("plan_id", S), ("plan_name", S), ("plan_description", S)],
    "plan_rates": [("rate_id", S), ("plan_id", S), ("charge_item", S), ("unit", S), ("unit_price", I),
                   ("included_qty", I), ("effective_from", D), ("effective_to", D)],
    "contracts": [("contract_id", S), ("customer_id", S), ("plan_id", S), ("contract_start_date", D),
                  ("contract_end_date", D), ("contract_status", S), ("discount_pct", I), ("contract_note", S)],
    "staff": [("staff_id", S), ("staff_name", S), ("role", S)],
    "usage_records": [("usage_id", S), ("contract_id", S), ("usage_type", S), ("usage_period_start", D),
                      ("usage_period_end", D), ("quantity", I), ("collected_at", T)],
    "invoices": [("invoice_id", S), ("contract_id", S), ("billing_period_start", D), ("billing_period_end", D),
                 ("invoice_date", D), ("due_date", D), ("base_fee_amount", I), ("usage_fee_amount", I),
                 ("subtotal_amount", I), ("applied_discount_pct", I), ("discount_amount", I), ("supply_amount", I),
                 ("vat_amount", I), ("total_amount", I), ("invoice_status", S), ("issued_at", T)],
    "invoice_lines": [("line_id", S), ("invoice_id", S), ("line_no", I), ("charge_item", S), ("rate_id", S),
                      ("billed_qty", I), ("applied_included_qty", I), ("billable_qty", I), ("applied_unit_price", I),
                      ("line_amount", I)],
    "payments": [("payment_id", S), ("invoice_id", S), ("payment_date", D), ("payment_amount", I),
                 ("payment_method", S), ("payment_status", S)],
    "disputes": [("dispute_id", S), ("invoice_id", S), ("received_at", T), ("channel", S), ("dispute_type", S),
                 ("customer_request", S), ("dispute_status", S), ("assigned_staff_id", S), ("resolved_at", T),
                 ("resolution_summary", S)],
    "detection_results": [("detection_id", S), ("run_id", S), ("rule_code", S), ("invoice_id", S), ("line_id", S),
                          ("finding_type", S), ("severity", S), ("expected_value", S), ("actual_value", S),
                          ("impact_amount", I), ("evidence", S), ("detected_at", T), ("review_status", S)],
    "corrections": [("correction_id", S), ("invoice_id", S), ("dispute_id", S), ("detection_id", S),
                    ("before_supply_amount", I), ("before_vat_amount", I), ("before_total_amount", I),
                    ("after_supply_amount", I), ("after_vat_amount", I), ("after_total_amount", I),
                    ("correction_amount", I), ("reason_code", S), ("reason_detail", S), ("settlement_method", S),
                    ("correction_status", S), ("requested_by", S), ("requested_at", T), ("approved_by", S),
                    ("processed_at", T)],
    "status_history": [("history_id", S), ("entity_type", S), ("entity_id", S), ("from_status", S),
                       ("to_status", S), ("changed_by", S), ("changed_at", T), ("note", S)],
}

PRIMARY_KEYS: dict[str, str] = {name: cols[0][0] for name, cols in TABLE_SCHEMAS.items()}
"""모든 표의 첫 컬럼이 PK다 (설계서 STEP 1)."""

VIOLATION_COLUMNS = ["check", "table", "row_id", "column", "value", "message"]
_INT = re.compile(r"-?\d+")
_DATETIME_FORMAT = "%Y-%m-%d %H:%M:%S"


@dataclass
class LoadedData:
    tables: dict[str, pd.DataFrame]  # 타입이 맞춰진 표
    format_violations: pd.DataFrame = field(default_factory=lambda: pd.DataFrame(columns=VIOLATION_COLUMNS))


def _parse(kind: str, value: str):
    """문자열 하나를 타입에 맞게 바꾼다. 빈칸은 None, 맞지 않으면 ValueError."""
    if value == "":
        return None
    if kind == S:
        return value
    if kind == I:
        if not _INT.fullmatch(value):
            raise ValueError("정수가 아닙니다")
        return int(value)
    if kind == D:
        if len(value) != 10:
            raise ValueError("날짜 형식(YYYY-MM-DD)이 아닙니다")
        return date.fromisoformat(value)
    return datetime.strptime(value, _DATETIME_FORMAT)


def parse_text_table(name: str, text: pd.DataFrame) -> tuple[pd.DataFrame, list[dict]]:
    """문자열 표(모든 칸이 str)를 스키마대로 바꾼다. (타입이 맞춰진 표, 형식 위반 목록)"""
    schema = TABLE_SCHEMAS[name]
    expected_cols = [c for c, _ in schema]
    violations: list[dict] = []
    if list(text.columns) != expected_cols:
        violations.append({
            "check": "T00", "table": name, "row_id": "", "column": "",
            "value": ",".join(text.columns), "message": f"컬럼이 설계와 다릅니다 (기대: {','.join(expected_cols)})",
        })
        return pd.DataFrame(columns=expected_cols), violations

    pk = expected_cols[0]
    out = {}
    for col, kind in schema:
        values = []
        for row_id, raw in zip(text[pk], text[col], strict=True):
            try:
                values.append(_parse(kind, raw))
            except ValueError as exc:
                violations.append({"check": "T00", "table": name, "row_id": row_id, "column": col, "value": raw,
                                   "message": f"{kind} 형식 위반: {exc}"})
                values.append(None)
        if kind == I:
            out[col] = pd.array(values, dtype="Int64")
        else:
            out[col] = pd.Series(values, dtype=object)
    return pd.DataFrame(out, columns=expected_cols), violations


def _read_text_csv(raw: bytes) -> pd.DataFrame:
    return pd.read_csv(io.BytesIO(raw), dtype=str, keep_default_na=False)


def load_app_data(folder: Path) -> LoadedData:
    """app_data 폴더의 13개 CSV를 읽는다. 파일이 없거나 형식이 틀리면 형식 위반으로 보고한다."""
    folder = Path(folder)
    tables, violations = {}, []
    for name, schema in TABLE_SCHEMAS.items():
        path = folder / f"{name}.csv"
        if not path.exists():
            violations.append({"check": "T00", "table": name, "row_id": "", "column": "", "value": "",
                               "message": "파일이 없습니다"})
            tables[name] = pd.DataFrame(columns=[c for c, _ in schema])
            continue
        tables[name], v = parse_text_table(name, _read_text_csv(path.read_bytes()))
        violations += v
    extra = sorted(p.stem for p in folder.glob("*.csv") if p.stem not in TABLE_SCHEMAS)
    for name in extra:
        violations.append({"check": "T22-a", "table": name, "row_id": "", "column": "", "value": "",
                           "message": "설계에 없는 표가 앱 데이터 폴더에 있습니다"})
    return LoadedData(tables, pd.DataFrame(violations, columns=VIOLATION_COLUMNS))


def load_app_frames(frames: dict[str, pd.DataFrame]) -> LoadedData:
    """메모리의 표를 파일과 같은 CSV 형식으로 바꾼 뒤 읽는다 (파일과 똑같은 검사를 하기 위해)."""
    tables, violations = {}, []
    for name, schema in TABLE_SCHEMAS.items():
        if name not in frames:
            violations.append({"check": "T00", "table": name, "row_id": "", "column": "", "value": "",
                               "message": "표가 없습니다"})
            tables[name] = pd.DataFrame(columns=[c for c, _ in schema])
            continue
        tables[name], v = parse_text_table(name, _read_text_csv(canonical_csv(frames[name])))
        violations += v
    for name in sorted(set(frames) - set(TABLE_SCHEMAS)):
        violations.append({"check": "T22-a", "table": name, "row_id": "", "column": "", "value": "",
                           "message": "설계에 없는 표입니다"})
    return LoadedData(tables, pd.DataFrame(violations, columns=VIOLATION_COLUMNS))
