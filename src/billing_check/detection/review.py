"""탐지 결과를 사람이 확인해 '오류 아님'으로 닫는다 (OPEN → DISMISSED).

- 처리 담당자(OPERATOR)만, 사유를 적어야 한다. 사유는 처리 이력 메모에 남는다.
- 청구 오류(R01~R04)는 닫을 수 없다. 원천 재계산으로 차이가 확인된 것이라 정정으로만 처리한다.
- 청구 오류가 함께 있는 청구서의 R07(비정상 증가)도 닫을 수 없다. 증가 원인이 그 오류일 수 있다.
- 상태 변경과 이력 기록은 한 트랜잭션이다. 탐지 내용(금액·근거)은 바꾸지 않는다.
"""

from __future__ import annotations

from datetime import datetime

import psycopg

from billing_check.codes import CORRECTABLE_RULES, EntityType, ReviewStatus, RuleCode, StaffRole
from billing_check.history import recorder


class ReviewError(ValueError):
    pass


def dismiss_block(conn: psycopg.Connection, detection_id: str) -> str | None:
    """이 탐지를 '오류 아님'으로 닫을 수 없는 이유. 닫을 수 있으면 None."""
    row = conn.execute("SELECT invoice_id, run_id, rule_code, review_status FROM detection_results WHERE detection_id = %s",
                       (detection_id,)).fetchone()
    if row is None:
        return f"탐지 결과 {detection_id}가 없습니다"
    invoice_id, run_id, rule, status = row
    if status != ReviewStatus.OPEN:
        return f"{detection_id}: 이미 검토가 끝난 탐지입니다 ({status})"
    if RuleCode(rule) in CORRECTABLE_RULES:
        return f"{detection_id}: 재계산으로 확인된 청구 오류({rule})는 '오류 아님'으로 닫을 수 없습니다. 정정으로 처리하세요"
    pending = conn.execute("SELECT correction_id FROM corrections WHERE invoice_id = %s AND correction_status = 'REQUESTED'",
                           (invoice_id,)).fetchone()
    if pending:
        return f"{detection_id}: 이 청구서의 정정 {pending[0]}이(가) 승인 대기 중입니다"
    if rule == RuleCode.R07:
        error = conn.execute("SELECT detection_id FROM detection_results WHERE invoice_id = %s AND run_id = %s "
                             "AND rule_code = ANY(%s) ORDER BY rule_code, detection_id LIMIT 1",
                             (invoice_id, run_id, [r.value for r in CORRECTABLE_RULES])).fetchone()
        if error:
            return f"{detection_id}: 같은 청구서에 청구 오류({error[0]})가 있어 증가 경고를 닫을 수 없습니다"
    return None


def dismiss(conn: psycopg.Connection, detection_id: str, staff_id: str, at: datetime, reason: str) -> None:
    """'오류 아님'으로 닫는다 (OPEN → DISMISSED)."""
    if not reason or not reason.strip():
        raise ReviewError("'오류 아님'으로 닫는 사유가 필요합니다")
    with conn.transaction():
        row = conn.execute("SELECT detected_at FROM detection_results WHERE detection_id = %s FOR UPDATE",
                           (detection_id,)).fetchone()
        blocked = dismiss_block(conn, detection_id)
        if blocked:
            raise ReviewError(blocked)
        staff = conn.execute("SELECT role FROM staff WHERE staff_id = %s", (staff_id,)).fetchone()
        if staff is None or staff[0] != StaffRole.OPERATOR:
            raise ReviewError(f"직원 {staff_id}은(는) 처리 담당자(OPERATOR)가 아닙니다")
        if at < row[0]:
            raise ReviewError(f"{detection_id}: 처리 시각 {at}이 탐지 시각 {row[0]}보다 빠릅니다")
        conn.execute("UPDATE detection_results SET review_status = %s WHERE detection_id = %s",
                     (ReviewStatus.DISMISSED.value, detection_id))
        recorder.record(conn, EntityType.DETECTION, detection_id, ReviewStatus.OPEN, ReviewStatus.DISMISSED,
                        staff_id, at, f"오류 아님: {reason.strip()}")
