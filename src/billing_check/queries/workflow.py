"""이의제기 처리·정정 승인 화면 조회 (계획서 2.9 ③④)."""

from __future__ import annotations

import pandas as pd
import psycopg

from billing_check.detection.data import DetectionData
from billing_check.disputes.diagnosis import DiagnosisContext, DiagnosisError
from billing_check.queries.common import frame, latest_run


def staff(conn: psycopg.Connection) -> pd.DataFrame:
    return frame(conn, "SELECT staff_id, staff_name, role FROM staff WHERE role <> 'SYSTEM' ORDER BY staff_id")


def disputes_table(conn: psycopg.Connection) -> pd.DataFrame:
    return frame(conn, """SELECT dispute_id, invoice_id, received_at, channel, dispute_type, dispute_status,
                                 assigned_staff_id, resolved_at, customer_request, resolution_summary
                          FROM disputes ORDER BY dispute_id""")


def corrections_table(conn: psycopg.Connection) -> pd.DataFrame:
    return frame(conn, """SELECT correction_id, invoice_id, dispute_id, detection_id, reason_code, reason_detail,
                                 before_supply_amount, before_vat_amount, before_total_amount,
                                 after_supply_amount, after_vat_amount, after_total_amount, correction_amount,
                                 settlement_method, correction_status, requested_by, requested_at,
                                 approved_by, processed_at
                          FROM corrections ORDER BY correction_id""")


def history(conn: psycopg.Connection, entity_ids: list[str]) -> pd.DataFrame:
    """대상들의 처리 이력 (시각 순)."""
    return frame(conn, """SELECT h.changed_at, h.entity_type, h.entity_id, h.from_status, h.to_status,
                                 h.changed_by, s.staff_name, h.note
                          FROM status_history h JOIN staff s ON s.staff_id = h.changed_by
                          WHERE h.entity_id = ANY(%s) ORDER BY h.changed_at, h.history_id""", (entity_ids,))


def uncorrected_errors(conn: psycopg.Connection, run_id: str) -> pd.DataFrame:
    """정정 요청을 할 수 있는 청구 오류(R01~R04) 청구서: 대표 탐지(R01→R04 순) 1건씩, 요청 중·승인된 정정이 없는 것."""
    return frame(conn, """SELECT DISTINCT ON (d.invoice_id) d.invoice_id, d.detection_id, d.rule_code, d.impact_amount,
                                 (SELECT x.dispute_id FROM disputes x WHERE x.invoice_id = d.invoice_id LIMIT 1) AS dispute_id
                          FROM detection_results d
                          WHERE d.run_id = %s AND d.severity = 'ERROR' AND d.rule_code IN ('R01', 'R02', 'R03', 'R04')
                            AND NOT EXISTS (SELECT 1 FROM corrections c WHERE c.invoice_id = d.invoice_id
                                            AND c.correction_status IN ('REQUESTED', 'APPROVED'))
                          ORDER BY d.invoice_id, d.rule_code, d.detection_id""", (run_id,))


def diagnosis_context(conn: psycopg.Connection, data: DetectionData) -> DiagnosisContext:
    """미리 만들어 둔 원천 데이터(data)에 지금 DB의 이의제기·최신 탐지 결과를 붙인 진단 입력."""
    run = latest_run(conn)
    if run is None:
        raise DiagnosisError("탐지 결과가 없습니다. 먼저 scripts/run_detection.py를 실행하세요.")
    cur = conn.execute("""SELECT detection_id, rule_code, invoice_id, line_id, severity, impact_amount, evidence
                          FROM detection_results WHERE run_id = %s ORDER BY detection_id""", (run,))
    cols = [c.name for c in cur.description]
    detections = [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]
    disputes = {r["dispute_id"]: r for r in disputes_table(conn).to_dict("records")}
    return DiagnosisContext(data, disputes, run, detections)
