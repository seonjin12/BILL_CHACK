"""상태 변경 이력 기록 (설계서 STEP 2 ⑬, S9 결정 F6).

- `record`는 INSERT만 한다. 이 모듈에는 이력을 고치거나 지우는 기능이 없다.
- 허용된 상태 전이만 기록한다 (codes.ALLOWED_TRANSITIONS).
- 직전 이력의 to_status가 이번 from_status와 같아야 하고, 시각이 직전 이력보다 빠를 수 없다.
- 호출한 쪽의 트랜잭션 안에서 실행되도록 savepoint로 감싼다. 상태 변경과 이력이 함께 저장되거나 함께 취소된다.
"""

from __future__ import annotations

from datetime import datetime

import psycopg

from billing_check.codes import EntityType, is_allowed_transition


class HistoryError(ValueError):
    pass


CREATION_RECORDED = frozenset({EntityType.DISPUTE, EntityType.CORRECTION})
"""생성 이력(None → 첫 상태)을 남기는 대상. 탐지 결과는 생성 때 이력을 남기지 않으므로(S7 결정) 첫 이력이 OPEN에서 시작한다."""


def last_change(conn: psycopg.Connection, entity_type: EntityType, entity_id: str) -> tuple[str, datetime] | None:
    row = conn.execute(
        """SELECT to_status, changed_at FROM status_history WHERE entity_type = %s AND entity_id = %s
           ORDER BY changed_at DESC, history_id DESC LIMIT 1""", (entity_type.value, entity_id)).fetchone()
    return (row[0], row[1]) if row else None


def record(conn: psycopg.Connection, entity_type: EntityType, entity_id: str, from_status: str | None, to_status: str,
           changed_by: str, changed_at: datetime, note: str | None = None) -> str:
    if not is_allowed_transition(entity_type, from_status, to_status):
        raise HistoryError(f"{entity_type} {entity_id}: {from_status or '(생성)'} → {to_status} 전이는 허용되지 않습니다")
    with conn.transaction():
        conn.execute("LOCK TABLE status_history IN EXCLUSIVE MODE")
        last = last_change(conn, entity_type, entity_id)
        if last is not None:
            if last[0] != from_status:
                raise HistoryError(f"{entity_id}: 마지막 이력 상태({last[0]})와 변경 전 상태({from_status})가 다릅니다")
            if changed_at < last[1]:
                raise HistoryError(f"{entity_id}: 변경 시각 {changed_at}이 직전 이력({last[1]})보다 빠릅니다")
        elif from_status is not None and entity_type in CREATION_RECORDED:
            raise HistoryError(f"{entity_id}: 이전 이력이 없는데 변경 전 상태가 {from_status}입니다")
        n = conn.execute("SELECT max(substring(history_id from 2)::int) FROM status_history").fetchone()[0] or 0
        history_id = f"H{n + 1:07d}"
        conn.execute(
            """INSERT INTO status_history (history_id, entity_type, entity_id, from_status, to_status, changed_by,
               changed_at, note) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
            (history_id, entity_type.value, entity_id, from_status, to_status, changed_by, changed_at, note))
    return history_id
