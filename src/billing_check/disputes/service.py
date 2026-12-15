"""이의제기 상태 처리 (S9 결정 F3·F5·F6).

- 상태 변경과 이력 기록은 **한 트랜잭션**이다. 하나라도 실패하면 둘 다 저장되지 않는다.
- 허용된 전이만 가능하다: (생성) → RECEIVED → IN_REVIEW → RESOLVED_CORRECTED / RESOLVED_NO_ERROR. 종결은 끝.
- 검토 시작은 처리 담당자(OPERATOR)만, 종결은 배정된 담당자만 할 수 있다.
- '정정 필요'로 진단된 이의제기는 정상 종결할 수 없다. 승인된 정정이 있어야 정정 후 종결할 수 있다 (S10).
- 청구서·결제·탐지 결과는 바꾸지 않는다.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import psycopg

from billing_check.codes import (
    DisputeChannel,
    DisputeStatus,
    DisputeType,
    EntityType,
    SettlementMethod,
    StaffRole,
    is_allowed_transition,
)
from billing_check.corrections.amounts import SETTLEMENT_NAMES
from billing_check.disputes.diagnosis import DiagnosisContext, diagnose
from billing_check.history import recorder

MAX_REQUEST_LENGTH = 1000  # disputes.customer_request 길이 제한과 같다


class DisputeError(ValueError):
    pass


def get(conn: psycopg.Connection, dispute_id: str) -> dict[str, Any]:
    cur = conn.execute("SELECT * FROM disputes WHERE dispute_id = %s", (dispute_id,))
    row = cur.fetchone()
    if row is None:
        raise DisputeError(f"이의제기 {dispute_id}가 없습니다")
    return dict(zip([c.name for c in cur.description], row, strict=True))


def _role(conn: psycopg.Connection, staff_id: str) -> str:
    row = conn.execute("SELECT role FROM staff WHERE staff_id = %s", (staff_id,)).fetchone()
    if row is None:
        raise DisputeError(f"직원 {staff_id}가 없습니다")
    return row[0]


def _check_transition(dispute: dict, to_status: DisputeStatus) -> None:
    if not is_allowed_transition(EntityType.DISPUTE, dispute["dispute_status"], to_status):
        raise DisputeError(f"{dispute['dispute_id']}: {dispute['dispute_status']} → {to_status} 는 허용되지 않습니다")


def _check_time(dispute: dict, at: datetime) -> None:
    if at < dispute["received_at"]:
        raise DisputeError(f"{dispute['dispute_id']}: 처리 시각 {at}이 접수 시각 {dispute['received_at']}보다 빠릅니다")


def receive(conn: psycopg.Connection, *, invoice_id: str, received_at: datetime, channel: str, dispute_type: str,
            customer_request: str) -> str:
    """새 이의제기 접수 (생성 → RECEIVED, 이력 changed_by = SYSTEM).

    끝까지 처리할 수 없는 접수는 거부한다: 같은 청구서에 미종결 이의제기가 있거나, 이미 정정이 요청·승인된 청구서
    (정정은 청구서마다 한 번이라 새 이의제기를 '정정 후 종결'할 수 없다)."""
    customer_request = (customer_request or "").strip()
    if not 1 <= len(customer_request) <= MAX_REQUEST_LENGTH:
        raise DisputeError(f"고객 요청 내용을 1~{MAX_REQUEST_LENGTH:,}자로 적어 주세요")
    if channel not in set(DisputeChannel) or dispute_type not in set(DisputeType):
        raise DisputeError(f"접수 경로({channel}) 또는 유형({dispute_type})이 올바르지 않습니다")
    with conn.transaction():
        conn.execute("LOCK TABLE disputes IN EXCLUSIVE MODE")
        invoice = conn.execute("SELECT invoice_date FROM invoices WHERE invoice_id = %s", (invoice_id,)).fetchone()
        if invoice is None:
            raise DisputeError(f"청구서 {invoice_id}가 없습니다")
        if received_at.date() <= invoice[0]:  # 무결성 검사 T12와 같은 기준
            raise DisputeError(f"접수 시각 {received_at}은 청구일 {invoice[0]} 다음 날부터여야 합니다")
        opened = conn.execute("SELECT dispute_id FROM disputes WHERE invoice_id = %s AND dispute_status = ANY(%s)",
                              (invoice_id, [DisputeStatus.RECEIVED.value, DisputeStatus.IN_REVIEW.value])).fetchone()
        if opened:
            raise DisputeError(f"{invoice_id}: 아직 종결되지 않은 이의제기 {opened[0]}가 있습니다. 그 건에서 처리하세요")
        corrected = conn.execute("SELECT correction_id FROM corrections WHERE invoice_id = %s "
                                 "AND correction_status IN ('REQUESTED', 'APPROVED')", (invoice_id,)).fetchone()
        if corrected:
            raise DisputeError(f"{invoice_id}: 이미 정정 {corrected[0]}이(가) 요청·승인된 청구서입니다. 정정 내용을 안내하세요")
        n = conn.execute("SELECT max(substring(dispute_id from 4)::int) FROM disputes").fetchone()[0] or 0
        dispute_id = f"DSP{n + 1:05d}"
        conn.execute(
            """INSERT INTO disputes (dispute_id, invoice_id, received_at, channel, dispute_type, customer_request,
               dispute_status) VALUES (%s, %s, %s, %s, %s, %s, %s)""",
            (dispute_id, invoice_id, received_at, channel, dispute_type, customer_request, DisputeStatus.RECEIVED.value))
        recorder.record(conn, EntityType.DISPUTE, dispute_id, None, DisputeStatus.RECEIVED, "SYSTEM", received_at,
                        f"고객 이의제기 접수 ({channel})")
    return dispute_id


def start_review(conn: psycopg.Connection, dispute_id: str, staff_id: str, at: datetime) -> None:
    """담당자를 배정하고 검토를 시작한다 (RECEIVED → IN_REVIEW)."""
    with conn.transaction():
        dispute = get(conn, dispute_id)
        _check_transition(dispute, DisputeStatus.IN_REVIEW)
        if _role(conn, staff_id) != StaffRole.OPERATOR:
            raise DisputeError(f"직원 {staff_id}은(는) 처리 담당자(OPERATOR)가 아닙니다")
        _check_time(dispute, at)
        conn.execute("UPDATE disputes SET dispute_status = %s, assigned_staff_id = %s WHERE dispute_id = %s",
                     (DisputeStatus.IN_REVIEW.value, staff_id, dispute_id))
        recorder.record(conn, EntityType.DISPUTE, dispute_id, DisputeStatus.RECEIVED, DisputeStatus.IN_REVIEW,
                        staff_id, at, f"담당자 {staff_id} 배정, 검토 시작")


def resolve_no_error(conn: psycopg.Connection, dispute_id: str, staff_id: str, at: datetime, summary: str, *,
                     as_of_date: date, context: DiagnosisContext | None = None) -> None:
    """청구 정상으로 안내하고 종결한다 (IN_REVIEW → RESOLVED_NO_ERROR). 정정이 필요한 건은 거부한다."""
    if not summary or not summary.strip():
        raise DisputeError("종결 요약(resolution_summary)이 필요합니다")
    ctx = context or DiagnosisContext.from_db(conn, as_of_date)
    if diagnose(ctx, dispute_id).needs_correction:
        raise DisputeError(f"{dispute_id}: 청구 오류가 확인된 이의제기는 정상 종결할 수 없습니다 (정정 후 종결)")
    with conn.transaction():
        dispute = get(conn, dispute_id)
        _check_transition(dispute, DisputeStatus.RESOLVED_NO_ERROR)
        if dispute["assigned_staff_id"] != staff_id:
            raise DisputeError(f"{dispute_id}: 배정된 담당자({dispute['assigned_staff_id']})만 종결할 수 있습니다")
        _check_time(dispute, at)
        conn.execute(
            """UPDATE disputes SET dispute_status = %s, resolved_at = %s, resolution_summary = %s
               WHERE dispute_id = %s""", (DisputeStatus.RESOLVED_NO_ERROR.value, at, summary, dispute_id))
        recorder.record(conn, EntityType.DISPUTE, dispute_id, DisputeStatus.IN_REVIEW, DisputeStatus.RESOLVED_NO_ERROR,
                        staff_id, at, "청구 정상 안내 후 종결")


def resolve_with_correction(conn: psycopg.Connection, dispute_id: str, staff_id: str, at: datetime,
                            summary: str | None = None) -> str:
    """승인된 정정이 있는 이의제기를 종결한다 (IN_REVIEW → RESOLVED_CORRECTED). 근거가 된 정정 ID를 돌려준다."""
    with conn.transaction():
        dispute = get(conn, dispute_id)
        _check_transition(dispute, DisputeStatus.RESOLVED_CORRECTED)
        if dispute["assigned_staff_id"] != staff_id:
            raise DisputeError(f"{dispute_id}: 배정된 담당자({dispute['assigned_staff_id']})만 종결할 수 있습니다")
        row = conn.execute(
            """SELECT correction_id, correction_amount, settlement_method, processed_at FROM corrections
               WHERE dispute_id = %s AND correction_status = 'APPROVED' ORDER BY processed_at DESC, correction_id DESC
               LIMIT 1""", (dispute_id,)).fetchone()
        if row is None:
            raise DisputeError(f"{dispute_id}: 승인된 정정이 없어 정정 후 종결할 수 없습니다")
        correction_id, amount, method, processed_at = row
        _check_time(dispute, at)
        if at < processed_at:
            raise DisputeError(f"{dispute_id}: 종결 시각 {at}이 정정 승인 시각 {processed_at}보다 빠릅니다")
        text = summary or (f"청구 오류를 확인해 정정했습니다. 정정 {correction_id} 승인, 정정 금액 {int(amount):+,}원 "
                           f"({SETTLEMENT_NAMES[SettlementMethod(method)]}).")
        conn.execute(
            """UPDATE disputes SET dispute_status = %s, resolved_at = %s, resolution_summary = %s
               WHERE dispute_id = %s""", (DisputeStatus.RESOLVED_CORRECTED.value, at, text, dispute_id))
        recorder.record(conn, EntityType.DISPUTE, dispute_id, DisputeStatus.IN_REVIEW, DisputeStatus.RESOLVED_CORRECTED,
                        staff_id, at, f"정정 {correction_id} 승인 후 종결")
    return correction_id
