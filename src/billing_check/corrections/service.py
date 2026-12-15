"""정정 요청·승인·반려 (설계서 1.2 ⑫, 구현 계획서 2.7, S10 결정 G2~G7).

- 상태: (생성) → REQUESTED → APPROVED / REJECTED. 상태 변경과 이력(status_history)은 한 트랜잭션이다.
- 이 모듈은 원본 표(invoices·invoice_lines·payments)를 읽기만 한다. 정정은 corrections에 따로 쌓는다(T21).
- 정정 금액은 corrections.amounts의 순수 함수로 계산한다: 정정 전 = 원 청구서 + 승인된 정정 합, 정정 후 = 원천 재계산.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import psycopg

from billing_check.codes import (
    CORRECTABLE_RULES,
    RULE_REASON,
    CorrectionStatus,
    DisputeStatus,
    EntityType,
    ReviewStatus,
    RuleCode,
    Severity,
    StaffRole,
)
from billing_check.corrections.amounts import Amounts, CorrectionAmounts, compute, settlement_method
from billing_check.detection.data import DetectionData
from billing_check.history import recorder


class CorrectionError(ValueError):
    pass


def _row(conn: psycopg.Connection, sql: str, params: tuple) -> dict[str, Any] | None:
    cur = conn.execute(sql, params)
    row = cur.fetchone()
    return dict(zip([c.name for c in cur.description], row, strict=True)) if row else None


def get(conn: psycopg.Connection, correction_id: str) -> dict[str, Any]:
    row = _row(conn, "SELECT * FROM corrections WHERE correction_id = %s", (correction_id,))
    if row is None:
        raise CorrectionError(f"정정 {correction_id}가 없습니다")
    return row


def staff_role(conn: psycopg.Connection, staff_id: str) -> str:
    row = conn.execute("SELECT role FROM staff WHERE staff_id = %s", (staff_id,)).fetchone()
    if row is None:
        raise CorrectionError(f"직원 {staff_id}가 없습니다")
    return row[0]


def approved_deltas(conn: psycopg.Connection, invoice_id: str) -> list[Amounts]:
    rows = conn.execute(
        """SELECT after_supply_amount - before_supply_amount, after_vat_amount - before_vat_amount,
                  after_total_amount - before_total_amount
           FROM corrections WHERE invoice_id = %s AND correction_status = 'APPROVED' ORDER BY correction_id""",
        (invoice_id,)).fetchall()
    return [Amounts(int(s), int(v), int(t)) for s, v, t in rows]


def original_amounts(conn: psycopg.Connection, invoice_id: str) -> Amounts:
    row = conn.execute("SELECT supply_amount, vat_amount, total_amount FROM invoices WHERE invoice_id = %s",
                       (invoice_id,)).fetchone()
    if row is None:
        raise CorrectionError(f"청구서 {invoice_id}가 없습니다")
    return Amounts(int(row[0]), int(row[1]), int(row[2]))


def preview(conn: psycopg.Connection, invoice_id: str, data: DetectionData) -> CorrectionAmounts:
    """지금 요청하면 만들어질 정정 금액 (DB를 바꾸지 않는다)."""
    a = data.views[invoice_id].priced.amount
    return compute(original_amounts(conn, invoice_id), approved_deltas(conn, invoice_id),
                   Amounts(a.supply_amount, a.vat_amount, a.total_amount))


def request_correction(conn: psycopg.Connection, invoice_id: str, detection_id: str, requested_by: str,
                       requested_at: datetime, *, data: DetectionData | None = None, as_of_date: date | None = None,
                       dispute_id: str | None = None) -> str:
    """정정을 요청한다 (생성 → REQUESTED). data가 없으면 DB에서 원천 데이터를 읽어 다시 계산한다."""
    detection = _row(conn, "SELECT * FROM detection_results WHERE detection_id = %s", (detection_id,))
    if detection is None:
        raise CorrectionError(f"탐지 결과 {detection_id}가 없습니다")
    if detection["invoice_id"] != invoice_id:
        raise CorrectionError(f"탐지 결과 {detection_id}는 청구서 {detection['invoice_id']}의 것입니다")
    rule = RuleCode(detection["rule_code"])
    if rule not in CORRECTABLE_RULES or detection["severity"] != Severity.ERROR:
        raise CorrectionError(f"{rule} 탐지로는 청구 정정을 만들 수 없습니다 (청구 금액 오류 R01~R04만, 수납·경고 제외)")
    if staff_role(conn, requested_by) != StaffRole.OPERATOR:
        raise CorrectionError(f"직원 {requested_by}은(는) 처리 담당자(OPERATOR)가 아닙니다")
    if requested_at < detection["detected_at"]:
        raise CorrectionError(f"요청 시각 {requested_at}이 탐지 시각 {detection['detected_at']}보다 빠릅니다")
    if dispute_id is not None:
        dispute = _row(conn, "SELECT * FROM disputes WHERE dispute_id = %s", (dispute_id,))
        if dispute is None:
            raise CorrectionError(f"이의제기 {dispute_id}가 없습니다")
        if dispute["invoice_id"] != invoice_id:
            raise CorrectionError(f"이의제기 {dispute_id}는 청구서 {dispute['invoice_id']}의 것입니다")
        if dispute["dispute_status"] != DisputeStatus.IN_REVIEW:
            raise CorrectionError(f"이의제기 {dispute_id}가 검토 중이 아닙니다 ({dispute['dispute_status']})")

    if data is None:
        from billing_check.detection.runner import data_from_db

        if as_of_date is None:
            raise CorrectionError("원천 재계산에 기준일(as_of_date)이 필요합니다")
        data = data_from_db(conn, as_of_date)
    if int(detection["impact_amount"]) != data.views[invoice_id].impact:
        raise CorrectionError(f"{invoice_id}: 탐지 결과 {detection_id}의 금액이 지금 재계산과 다릅니다. 탐지를 다시 실행하세요.")
    contract_status = data.views[invoice_id].contract["contract_status"]

    with conn.transaction():
        conn.execute("LOCK TABLE corrections IN EXCLUSIVE MODE")
        if conn.execute("SELECT 1 FROM corrections WHERE invoice_id = %s AND correction_status = 'REQUESTED'",
                        (invoice_id,)).fetchone():
            raise CorrectionError(f"{invoice_id}에 이미 요청 중인 정정이 있습니다")
        amounts = preview(conn, invoice_id, data)
        if amounts.correction_amount == 0:
            raise CorrectionError(f"{invoice_id}: 정정 금액이 0입니다 (이미 정정되었거나 오류가 없음)")
        n = conn.execute("SELECT max(substring(correction_id from 4)::int) FROM corrections").fetchone()[0] or 0
        correction_id = f"COR{n + 1:05d}"
        b, a = amounts.before, amounts.after
        conn.execute(
            """INSERT INTO corrections (correction_id, invoice_id, dispute_id, detection_id,
                   before_supply_amount, before_vat_amount, before_total_amount,
                   after_supply_amount, after_vat_amount, after_total_amount, correction_amount,
                   reason_code, reason_detail, settlement_method, correction_status, requested_by, requested_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (correction_id, invoice_id, dispute_id, detection_id, b.supply, b.vat, b.total, a.supply, a.vat, a.total,
             amounts.correction_amount, RULE_REASON[rule].value,
             (detection["evidence"] or {}).get("explanation") or f"{rule} 탐지 {detection_id}",
             settlement_method(amounts.correction_amount, contract_status).value, CorrectionStatus.REQUESTED.value,
             requested_by, requested_at))
        recorder.record(conn, EntityType.CORRECTION, correction_id, None, CorrectionStatus.REQUESTED, requested_by,
                        requested_at, f"정정 요청 {amounts.correction_amount:+,}원 (근거 {detection_id})")
    return correction_id


def _check_decision(conn: psycopg.Connection, correction: dict, approver_id: str, at: datetime) -> None:
    if correction["correction_status"] != CorrectionStatus.REQUESTED:
        raise CorrectionError(f"{correction['correction_id']}: 요청 중인 정정만 승인·반려할 수 있습니다 "
                              f"({correction['correction_status']})")
    if staff_role(conn, approver_id) != StaffRole.APPROVER:
        raise CorrectionError(f"직원 {approver_id}은(는) 승인 담당자(APPROVER)가 아닙니다")
    if approver_id == correction["requested_by"]:
        raise CorrectionError("요청자와 승인자가 같을 수 없습니다")
    if at < correction["requested_at"]:
        raise CorrectionError(f"처리 시각 {at}이 요청 시각 {correction['requested_at']}보다 빠릅니다")


def approve(conn: psycopg.Connection, correction_id: str, approver_id: str, at: datetime) -> None:
    """승인 (REQUESTED → APPROVED). 같은 실행의 그 청구서 청구 오류 탐지를 OPEN → CONFIRMED로 바꾼다."""
    with conn.transaction():
        c = get(conn, correction_id)
        _check_decision(conn, c, approver_id, at)
        conn.execute("UPDATE corrections SET correction_status = %s, approved_by = %s, processed_at = %s "
                     "WHERE correction_id = %s", (CorrectionStatus.APPROVED.value, approver_id, at, correction_id))
        recorder.record(conn, EntityType.CORRECTION, correction_id, CorrectionStatus.REQUESTED,
                        CorrectionStatus.APPROVED, approver_id, at, f"정정 승인 {int(c['correction_amount']):+,}원")
        rules = [r.value for r in CORRECTABLE_RULES]
        for (detection_id,) in conn.execute(
                """SELECT detection_id FROM detection_results
                   WHERE invoice_id = %s AND review_status = 'OPEN' AND severity = 'ERROR' AND rule_code = ANY(%s)
                     AND run_id = (SELECT run_id FROM detection_results WHERE detection_id = %s)
                   ORDER BY detection_id""", (c["invoice_id"], rules, c["detection_id"])).fetchall():
            conn.execute("UPDATE detection_results SET review_status = %s WHERE detection_id = %s",
                         (ReviewStatus.CONFIRMED.value, detection_id))
            recorder.record(conn, EntityType.DETECTION, detection_id, ReviewStatus.OPEN, ReviewStatus.CONFIRMED,
                            approver_id, at, f"정정 {correction_id} 승인으로 오류 확정")


def reject(conn: psycopg.Connection, correction_id: str, approver_id: str, at: datetime, reason: str) -> None:
    """반려 (REQUESTED → REJECTED). 사유는 이력 메모에 남긴다. 탐지 결과·이의제기는 그대로 둔다."""
    if not reason or not reason.strip():
        raise CorrectionError("반려 사유가 필요합니다")
    with conn.transaction():
        c = get(conn, correction_id)
        _check_decision(conn, c, approver_id, at)
        conn.execute("UPDATE corrections SET correction_status = %s, approved_by = %s, processed_at = %s "
                     "WHERE correction_id = %s", (CorrectionStatus.REJECTED.value, approver_id, at, correction_id))
        recorder.record(conn, EntityType.CORRECTION, correction_id, CorrectionStatus.REQUESTED,
                        CorrectionStatus.REJECTED, approver_id, at, f"정정 반려: {reason.strip()}")
