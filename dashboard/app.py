"""BILLING CHECK 대시보드 (S11) — 포트 8502.

실행 (billing_check 폴더에서, 가상환경을 켜고 DB 컨테이너를 켠 뒤):
    streamlit run dashboard/app.py --server.port 8502
기존 프로토타입(BILLFLOW/streamlit_app.py, 8501)과 따로 동작한다.
"""

import common
import labels as L
import streamlit as st

from billing_check.queries.common import ClockError
from billing_check.queries.workflow import staff

st.set_page_config(page_title="BILLING CHECK", page_icon=":material/receipt_long:", layout="wide")

try:
    people = staff(common.conn())
except Exception as exc:  # noqa: BLE001 — DB가 꺼져 있으면 화면에 안내
    st.error(f"DB에 접속할 수 없습니다: {exc}. billing_check 폴더에서 'docker compose up -d'로 DB를 켜세요.",
             title="DB 접속 실패")
    st.stop()

with st.sidebar:
    st.title("BILLING CHECK")
    records = people.to_dict("records")
    chosen = st.selectbox("사용자", records, key="user_choice",
                          format_func=lambda r: f"{r['staff_id']} {r['staff_name']} ({L.name(L.ROLE, r['role'])})")
    st.session_state["user"] = chosen
    st.caption(f"기준일 {common.as_of()} · DB {common.TARGET}")
    try:
        st.caption(f"다음 처리 시각 {common.action_time():%H:%M} (기준일 안 시뮬레이션 시각)")
    except ClockError as exc:
        st.warning(str(exc))

# 다른 화면에 다녀와도 첫 화면에서 고른 조건이 남게 한다 (화면을 떠나면 Streamlit이 위젯 값을 지움)
for key in ("pick_start", "pick_end", "pick_customer", "pick_result"):
    if key in st.session_state:
        st.session_state[key] = st.session_state[key]

page = st.navigation([
    st.Page("app_pages/overview.py", title="검증 현황", icon=":material/monitoring:", default=True),
    st.Page("app_pages/invoice.py", title="청구서 근거", icon=":material/receipt_long:"),
    st.Page("app_pages/disputes.py", title="이의제기 처리", icon=":material/support_agent:"),
    st.Page("app_pages/corrections.py", title="정정 승인", icon=":material/fact_check:"),
])
page.run()
