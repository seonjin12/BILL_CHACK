"""조회 공통 도구와 시뮬레이션 처리 시각 (S11 결정 H5)."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

import pandas as pd
import psycopg

DAY_START, DAY_END = time(9, 0), time(23, 59)


class ClockError(RuntimeError):
    """기준일 안에 더 이상 처리 시각을 정할 수 없음."""


def frame(conn: psycopg.Connection, sql: str, params: tuple = ()) -> pd.DataFrame:
    cur = conn.execute(sql, params)
    return pd.DataFrame(cur.fetchall(), columns=[c.name for c in cur.description])


def latest_run(conn: psycopg.Connection) -> str | None:
    return conn.execute("SELECT max(run_id) FROM detection_results").fetchone()[0]


def next_action_time(conn: psycopg.Connection, as_of_date: date) -> datetime:
    """화면에서 처리할 때 쓸 시각: 기준일 안에서 마지막 이력·탐지·정정 시각의 다음 1분 (09:01부터, 23:59까지).

    실제 시계(기준일 이후)를 쓰면 '기준일 이후 일시' 검사(T12)에 걸리고, 이력 순서도 어긋날 수 있다."""
    start, end = datetime.combine(as_of_date, DAY_START), datetime.combine(as_of_date, DAY_END)
    row = conn.execute(
        """SELECT greatest(
               (SELECT max(changed_at) FROM status_history),
               (SELECT max(detected_at) FROM detection_results),
               (SELECT max(greatest(requested_at, coalesce(processed_at, requested_at))) FROM corrections),
               (SELECT max(coalesce(resolved_at, received_at)) FROM disputes))""").fetchone()
    last = max(start, row[0]) if row[0] is not None else start
    at = last.replace(second=0, microsecond=0) + timedelta(minutes=1)
    if at > end:
        raise ClockError(f"기준일({as_of_date}) 안에서 처리할 수 있는 시각을 모두 썼습니다 (마지막 {last:%H:%M}). "
                         "시연 상태를 다시 만드세요.")
    return at
