"""화면 공통: DB 연결, 원천 데이터 캐시, 현재 사용자, 처리 시각, 처리 버튼 실행.

화면에는 계산식을 두지 않는다. 조회는 billing_check.queries, 상태 변경은 disputes·corrections 서비스를 쓴다.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from datetime import date, datetime

import psycopg
import streamlit as st

from billing_check.config import load_generation_config
from billing_check.corrections.service import CorrectionError
from billing_check.db.connection import connect
from billing_check.detection.data import DetectionData
from billing_check.detection.review import ReviewError
from billing_check.detection.runner import data_from_db
from billing_check.disputes.diagnosis import DiagnosisError
from billing_check.disputes.service import DisputeError
from billing_check.history.recorder import HistoryError
from billing_check.queries.common import ClockError, next_action_time

TARGET = os.environ.get("BILLING_CHECK_DASHBOARD_TARGET", "dev")
BUSINESS_ERRORS = (CorrectionError, DisputeError, ReviewError, HistoryError, DiagnosisError, ClockError)


@st.cache_resource
def _connection(target: str) -> psycopg.Connection:
    return connect(target)


def conn() -> psycopg.Connection:
    c = _connection(TARGET)
    if c.closed:
        _connection.clear()
        c = _connection(TARGET)
    return c


@st.cache_resource
def _data(target: str, as_of: date) -> DetectionData:
    """원천·청구·결제 데이터와 재계산 결과. 원본 표는 바뀌지 않으므로 한 번만 만든다."""
    return data_from_db(_connection(target), as_of)


def as_of() -> date:
    return load_generation_config().as_of_date


def data() -> DetectionData:
    return _data(TARGET, as_of())


def user() -> dict:
    return st.session_state.get("user") or {"staff_id": "S01", "staff_name": "", "role": "OPERATOR"}


def action_time() -> datetime:
    return next_action_time(conn(), as_of())


def run_action(fn: Callable[[datetime], str]) -> None:
    """처리 버튼: 시뮬레이션 시각을 정해 서비스 함수를 부르고, 결과를 다음 화면에 알린다.

    서비스가 거부하면(권한·상태 전이·시각 등) 오류 메시지만 보이고 DB는 바뀌지 않는다."""
    try:
        at = action_time()
        message = fn(at)
    except BUSINESS_ERRORS as exc:
        st.session_state["flash"] = ("error", str(exc))
    else:
        st.session_state["flash"] = ("success", f"{message} ({at:%Y-%m-%d %H:%M}, {user()['staff_id']})")
    st.rerun()


def show_flash() -> None:
    flash = st.session_state.pop("flash", None)
    if flash:
        kind, text = flash
        (st.success if kind == "success" else st.error)(text, title="처리 완료" if kind == "success" else "처리할 수 없음")


def open_invoice(invoice_id: str) -> None:
    st.session_state["invoice_id"] = invoice_id
    st.switch_page("app_pages/invoice.py")
