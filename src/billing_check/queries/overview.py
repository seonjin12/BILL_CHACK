"""검증 현황 화면 조회 (계획서 2.9 ①)."""

from __future__ import annotations

import pandas as pd
import psycopg

from billing_check.queries.common import frame


def invoice_list(conn: psycopg.Connection, run_id: str) -> pd.DataFrame:
    """검사한 전체 청구서와 고객·청구월·탐지 규칙 (첫 화면의 청구서 선택 창). 탐지 결과가 있는 청구서가 먼저 나온다."""
    return frame(conn, """SELECT i.invoice_id, c.customer_id, c.customer_name,
                                 to_char(i.billing_period_start, 'YYYY-MM') AS billing_month, i.total_amount,
                                 coalesce(string_agg(DISTINCT d.rule_code, ',' ORDER BY d.rule_code), '') AS rules
                          FROM invoices i JOIN contracts k USING (contract_id) JOIN customers c USING (customer_id)
                          LEFT JOIN detection_results d ON d.invoice_id = i.invoice_id AND d.run_id = %s
                          GROUP BY i.invoice_id, c.customer_id, c.customer_name
                          ORDER BY (count(d.detection_id) = 0), i.invoice_id""", (run_id,)).astype({"total_amount": "int64"})


def rule_summary(conn: psycopg.Connection, run_id: str) -> pd.DataFrame:
    """규칙별 탐지 건수·청구서 수·금액 영향 합 (금액 영향 = 청구 − 정상)."""
    df = frame(conn, """SELECT rule_code, severity, count(*) AS findings, count(DISTINCT invoice_id) AS invoices,
                               sum(impact_amount) AS impact_amount
                        FROM detection_results WHERE run_id = %s GROUP BY rule_code, severity ORDER BY rule_code""",
               (run_id,))
    return df.astype({"findings": "int64", "invoices": "int64", "impact_amount": "int64"})


def monthly_trend(conn: psycopg.Connection, run_id: str) -> pd.DataFrame:
    """청구월별·규칙별 탐지 청구서 수."""
    df = frame(conn, """SELECT to_char(i.billing_period_start, 'YYYY-MM') AS billing_month, d.rule_code,
                               count(DISTINCT d.invoice_id) AS invoices
                        FROM detection_results d JOIN invoices i USING (invoice_id)
                        WHERE d.run_id = %s GROUP BY 1, 2 ORDER BY 1, 2""", (run_id,))
    return df.astype({"invoices": "int64"})


def undisputed_errors(conn: psycopg.Connection, run_id: str) -> pd.DataFrame:
    """고객 이의제기 없이 시스템이 찾은 오류 (ERROR)."""
    return frame(conn, """SELECT d.detection_id, d.rule_code, d.invoice_id, d.impact_amount, d.review_status,
                                 d.evidence->>'explanation' AS explanation
                          FROM detection_results d
                          WHERE d.run_id = %s AND d.severity = 'ERROR'
                            AND NOT EXISTS (SELECT 1 FROM disputes x WHERE x.invoice_id = d.invoice_id)
                          ORDER BY d.rule_code, d.invoice_id""", (run_id,))


def workload(conn: psycopg.Connection, run_id: str) -> dict[str, dict[str, int]]:
    """처리 현황: 이의제기·정정·탐지 검토 상태별 건수."""
    def counts(sql: str, params: tuple = ()) -> dict[str, int]:
        return {k: int(v) for k, v in conn.execute(sql, params).fetchall()}
    return {
        "disputes": counts("SELECT dispute_status, count(*) FROM disputes GROUP BY 1"),
        "corrections": counts("SELECT correction_status, count(*) FROM corrections GROUP BY 1"),
        "detections": counts("SELECT review_status, count(*) FROM detection_results WHERE run_id = %s GROUP BY 1",
                             (run_id,)),
    }
