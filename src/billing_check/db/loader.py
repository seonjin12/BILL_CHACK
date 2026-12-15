"""DB 초기화·적재·내보내기·검증 (S5).

- 초기화: public 스키마를 지우고 sql/01_schema.sql, 02_views.sql을 다시 실행한다.
- 적재(결정 B6): 13개 표를 부모 표부터 COPY로, **하나의 트랜잭션**에서 넣는다. 하나라도 실패하면 전부 되돌린다.
- 검증(결정 B7): ① 행 수 = CSV ② DB → CSV 왕복 비교 ③ DB에서 꺼낸 데이터로 S4 무결성 검사.
  (정답 기반 품질 검사는 정답 파일이 필요해 scripts/load_db.py에서 함께 돌린다 — 이 모듈은 정답을 읽지 않는다.)
"""

from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd
import psycopg

from billing_check.config import PROJECT_ROOT, GenerationConfig
from billing_check.fingerprint import canonical_csv
from billing_check.validation.integrity import CheckResult, IntegrityContext, run_integrity_checks
from billing_check.validation.loading import PRIMARY_KEYS, TABLE_SCHEMAS, LoadedData, load_app_frames

SQL_FILES = [PROJECT_ROOT / "sql" / "01_schema.sql", PROJECT_ROOT / "sql" / "02_views.sql"]
LOAD_ORDER = [  # 부모 표부터 (FK 순서)
    "customers", "plans", "plan_rates", "staff", "contracts", "usage_records", "invoices",
    "invoice_lines", "payments", "disputes", "detection_results", "corrections", "status_history",
]
assert sorted(LOAD_ORDER) == sorted(TABLE_SCHEMAS)


class NotEmptyError(RuntimeError):
    """적재하려는 DB에 이미 데이터가 있을 때 (먼저 초기화해야 함)."""


def reset_schema(conn: psycopg.Connection) -> None:
    """public 스키마를 통째로 지우고 표·뷰를 다시 만든다."""
    with conn.transaction():
        conn.execute("DROP SCHEMA IF EXISTS public CASCADE")
        conn.execute("CREATE SCHEMA public")
        for path in SQL_FILES:
            conn.execute(path.read_text(encoding="utf-8"))


def table_counts(conn: psycopg.Connection) -> dict[str, int]:
    return {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in LOAD_ORDER}


def load_app_data_into_db(conn: psycopg.Connection, app_data: Path) -> dict[str, int]:
    """app_data 폴더의 13개 CSV를 한 트랜잭션으로 적재한다. 적재한 행 수를 돌려준다."""
    app_data = Path(app_data)
    if any(table_counts(conn).values()):
        raise NotEmptyError("DB에 이미 데이터가 있습니다. 먼저 초기화(reset)하세요.")
    with conn.transaction():
        for table in LOAD_ORDER:
            cols = ", ".join(c for c, _ in TABLE_SCHEMAS[table])
            with conn.cursor() as cur, cur.copy(f"COPY {table} ({cols}) FROM STDIN WITH (FORMAT csv, HEADER true, NULL '')") as copy:
                copy.write((app_data / f"{table}.csv").read_bytes())
    return table_counts(conn)


def export_table_csv(conn: psycopg.Connection, table: str) -> bytes:
    """표를 PK 순서로 CSV로 내보낸다 (적재할 때와 같은 형식)."""
    cols = ", ".join(c for c, _ in TABLE_SCHEMAS[table])
    buf = io.BytesIO()
    with conn.cursor() as cur, cur.copy(
        f"COPY (SELECT {cols} FROM {table} ORDER BY {PRIMARY_KEYS[table]}) TO STDOUT WITH (FORMAT csv, HEADER true, NULL '')"
    ) as copy:
        for chunk in copy:
            buf.write(chunk)
    return buf.getvalue()


def _text(raw: bytes) -> pd.DataFrame:
    return pd.read_csv(io.BytesIO(raw), dtype=str, keep_default_na=False)


def export_app_frames(conn: psycopg.Connection) -> dict[str, pd.DataFrame]:
    """DB의 13개 표를 문자열 표로 꺼낸다 (S4 검사에 그대로 넣을 수 있다)."""
    return {t: _text(export_table_csv(conn, t)) for t in LOAD_ORDER}


def sorted_canonical(raw: bytes, table: str) -> bytes:
    """PK로 정렬한 같은 형식의 CSV (파일 행 순서가 PK 순서가 아닌 표를 비교할 때)."""
    df = _text(raw)
    return canonical_csv(df.sort_values(PRIMARY_KEYS[table], kind="stable").reset_index(drop=True))


@dataclass
class RoundTrip:
    byte_identical: list[str] = field(default_factory=list)  # 파일 바이트 = DB 내보내기 바이트
    identical_after_pk_sort: list[str] = field(default_factory=list)  # 파일 행 순서만 다르고 내용 같음
    different: list[str] = field(default_factory=list)
    export_sha256: dict[str, str] = field(default_factory=dict)


def compare_round_trip(conn: psycopg.Connection, app_data: Path) -> RoundTrip:
    """DB → CSV로 다시 내보낸 결과가 적재한 파일과 같은지 비교한다."""
    rt = RoundTrip()
    for table in LOAD_ORDER:
        exported = export_table_csv(conn, table)
        original = (Path(app_data) / f"{table}.csv").read_bytes()
        rt.export_sha256[table] = hashlib.sha256(exported).hexdigest()
        if exported == original:
            rt.byte_identical.append(table)
        elif sorted_canonical(exported, table) == sorted_canonical(original, table):
            rt.identical_after_pk_sort.append(table)
        else:
            rt.different.append(table)
    return rt


def integrity_on_db(conn: psycopg.Connection, config: GenerationConfig) -> tuple[LoadedData, list[CheckResult]]:
    """DB에서 꺼낸 데이터에 S4 무결성 검사(T00~T13·T20·T22-a)를 돌린다."""
    data = load_app_frames(export_app_frames(conn))
    return data, run_integrity_checks(data, IntegrityContext.from_config(config))


def db_objects(conn: psycopg.Connection) -> dict[str, list[str]]:
    rows = conn.execute(
        "SELECT table_type, table_name FROM information_schema.tables WHERE table_schema = 'public' ORDER BY table_name"
    ).fetchall()
    return {
        "tables": [n for t, n in rows if t == "BASE TABLE"],
        "views": [n for t, n in rows if t == "VIEW"],
    }


def db_column_types(conn: psycopg.Connection) -> dict[str, list[tuple[str, str]]]:
    """표별 (컬럼, 설계서 표기 타입) — 예: ('customer_id', 'VARCHAR(10)'), ('quantity', 'BIGINT')."""
    rows = conn.execute(
        """SELECT table_name, column_name, data_type, character_maximum_length
           FROM information_schema.columns c
           JOIN information_schema.tables t USING (table_schema, table_name)
           WHERE table_schema = 'public' AND t.table_type = 'BASE TABLE'
           ORDER BY table_name, ordinal_position"""
    ).fetchall()
    names = {"character varying": "VARCHAR", "bigint": "BIGINT", "smallint": "SMALLINT", "date": "DATE",
             "timestamp without time zone": "TIMESTAMP", "text": "TEXT", "jsonb": "JSONB"}
    out: dict[str, list[tuple[str, str]]] = {}
    for table, col, dtype, length in rows:
        base = names.get(dtype, dtype.upper())
        out.setdefault(table, []).append((col, f"{base}({length})" if base == "VARCHAR" else base))
    return out
