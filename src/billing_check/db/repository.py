"""탐지 결과 저장 (S7, 결정 D6·D7).

- 실행할 때마다 새 실행 번호 `RUN-<기준일 YYYYMMDD>-NN`을 발급하고 결과를 추가한다. 이전 실행 결과는 지우지 않는다.
- detection_id는 DB의 마지막 번호 다음부터 이어 붙인다(`DET` + 6자리).
- 한 실행 = 한 트랜잭션. 표를 잠가 동시에 두 번 실행해도 번호가 겹치지 않게 한다.
- 처음 상태는 OPEN. 생성 시 상태 이력은 남기지 않는다(결정 D8).
"""

from __future__ import annotations

from datetime import date, datetime

import psycopg
from psycopg.types.json import Jsonb

from billing_check.codes import ReviewStatus
from billing_check.detection.finding import Finding

MAX_RUNS_PER_DAY = 99


class RunLimitError(RuntimeError):
    pass


def next_run_id(conn: psycopg.Connection, as_of_date: date) -> str:
    prefix = f"RUN-{as_of_date:%Y%m%d}-"
    row = conn.execute("SELECT max(run_id) FROM detection_results WHERE run_id LIKE %s", (prefix + "%",)).fetchone()
    n = int(row[0][len(prefix):]) + 1 if row[0] else 1
    if n > MAX_RUNS_PER_DAY:
        raise RunLimitError(f"{prefix}: 하루 실행 번호({MAX_RUNS_PER_DAY}회)를 모두 썼습니다")
    return f"{prefix}{n:02d}"


def next_detection_number(conn: psycopg.Connection) -> int:
    row = conn.execute("SELECT max(substring(detection_id from 4)::int) FROM detection_results").fetchone()
    return (row[0] or 0) + 1


def save_run(conn: psycopg.Connection, findings: list[Finding], *, as_of_date: date,
             detected_at: datetime) -> tuple[str, list[str]]:
    with conn.transaction():
        conn.execute("LOCK TABLE detection_results IN EXCLUSIVE MODE")
        run_id = next_run_id(conn, as_of_date)
        start = next_detection_number(conn)
        ids = [f"DET{start + i:06d}" for i in range(len(findings))]
        with conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO detection_results (detection_id, run_id, rule_code, invoice_id, line_id, finding_type,
                   severity, expected_value, actual_value, impact_amount, evidence, detected_at, review_status)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                [(det, run_id, f.rule_code.value, f.invoice_id, f.line_id, f.finding_type.value, f.severity.value,
                  f.expected_value, f.actual_value, f.impact_amount, Jsonb(f.evidence), detected_at,
                  ReviewStatus.OPEN.value) for det, f in zip(ids, findings, strict=True)],
            )
    return run_id, ids


def run_ids(conn: psycopg.Connection) -> list[str]:
    return [r[0] for r in conn.execute("SELECT DISTINCT run_id FROM detection_results ORDER BY run_id")]


def run_summary(conn: psycopg.Connection, run_id: str) -> dict[str, int]:
    rows = conn.execute("SELECT rule_code, count(*) FROM detection_results WHERE run_id = %s GROUP BY 1 ORDER BY 1",
                        (run_id,)).fetchall()
    return {r[0]: r[1] for r in rows}
