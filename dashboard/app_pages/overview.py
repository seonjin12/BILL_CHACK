"""① 검증 현황 — 최신 탐지 결과 요약, 월별 추이, 이의제기 없이 찾은 오류, 처리 현황."""

import common
import labels as L
import plotly.express as px
import streamlit as st

from billing_check.queries import overview
from billing_check.queries.common import latest_run

st.title("검증 현황")
common.show_flash()
db = common.conn()
run = latest_run(db)
if run is None:
    st.info("탐지 결과가 없습니다. scripts/run_detection.py 또는 scripts/prepare_demo.py --yes를 먼저 실행하세요.")
    st.stop()

invoices = overview.invoice_list(db, run)
months = sorted(invoices["billing_month"].unique())
st.session_state.setdefault("pick_start", months[0])
st.session_state.setdefault("pick_end", months[-1])


def keep_order(changed: str, other: str) -> None:
    """시작 달이 끝 달보다 늦어지면 방금 고른 달에 나머지 칸을 맞춘다."""
    if st.session_state["pick_start"] > st.session_state["pick_end"]:
        st.session_state[other] = st.session_state[changed]


with st.container(horizontal=True):
    st.selectbox("시작 달", months, key="pick_start", on_change=keep_order, args=("pick_start", "pick_end"))
    st.selectbox("끝 달", months, key="pick_end", on_change=keep_order, args=("pick_end", "pick_start"),
                 help="시작 달과 같게 고르면 한 달만 봅니다")
period = (st.session_state["pick_start"], st.session_state["pick_end"])
names = invoices.drop_duplicates("customer_id").set_index("customer_id")["customer_name"].sort_index()  # 기간과 무관하게 전체 고객
invoices = invoices[invoices["billing_month"].between(*period)]
total = len(invoices)
shown_period = period[0] if period[0] == period[1] else f"{period[0]} ~ {period[1]}"
scope = "전체 청구서" if period == (months[0], months[-1]) else "청구서"
st.markdown(f"{shown_period} **{scope} {total:,}건**을 검사한 결과입니다. 아래 목록·숫자·그래프가 모두 이 기간 기준입니다.")

summary = overview.rule_summary(db, run, period)
work = overview.workload(db, run, period)
billing = summary[summary["rule_code"].isin(["R01", "R02", "R03", "R04"])]
collection = summary[summary["rule_code"].isin(["R05", "R06"])]

ALL = "전체"
FOUND, CLEAN = "탐지 결과 있음", "이상 없음"
with st.container(border=True):
    st.markdown("**청구서 골라 보기**")
    with st.container(horizontal=True, vertical_alignment="bottom"):
        customer = st.selectbox("고객", [ALL, *names.index], key="pick_customer",
                                format_func=lambda c: c if c == ALL else f"{names[c]} ({c})")
        result = st.selectbox("검사 결과", [ALL, FOUND, CLEAN], key="pick_result")
    found = invoices
    if customer != ALL:
        found = found[found["customer_id"] == customer]
    if result != ALL:
        found = found[(found["rules"] != "") == (result == FOUND)]
    if found.empty:
        st.info("조건에 맞는 청구서가 없습니다. 기간·고객·검사 결과를 바꿔 보세요.")
    else:
        rows_by_id = found.set_index("invoice_id").to_dict("index")

        def invoice_label(invoice_id: str) -> str:
            r = rows_by_id[invoice_id]
            rules = ", ".join(L.name(L.RULE, code) for code in r["rules"].split(",")) if r["rules"] else CLEAN
            return f"{invoice_id} · {r['customer_name']} · {r['billing_month']} · {L.won(r['total_amount'])} · {rules}"

        with st.container(horizontal=True, vertical_alignment="bottom"):
            # 조건이 바뀌면 새 목록의 첫 청구서부터 보여 주도록 key를 조건에 맞춘다
            chosen = st.selectbox(f"청구서 ({len(found):,}건)", list(rows_by_id), format_func=invoice_label,
                                  key=f"pick_invoice_{customer}_{period[0]}_{period[1]}_{result}")
            if st.button("이 청구서 보기", type="primary", icon=":material/arrow_forward:"):
                common.open_invoice(chosen)

st.subheader(f"검사 요약 ({shown_period})")
st.caption(f"탐지 실행 {run} · 금액 영향 = 청구액 − 원천 데이터로 다시 계산한 정상 금액 (양수 = 과다 청구)")

with st.container(horizontal=True):
    st.metric("청구 오류 청구서", f"{int(billing['invoices'].sum())}건 / {total:,}건",
              help="R01~R04 — 원천 재계산과 청구액이 다른 청구서", border=True)
    st.metric("청구 오류 금액 영향", L.signed_won(billing["impact_amount"].sum()), border=True)
    st.metric("수납 문제 청구서", f"{int(collection['invoices'].sum())}건 / {total:,}건",
              help="R05 미결제 · R06 결제 불일치", border=True)
    st.metric("이의제기 미종결", f"{work['disputes'].get('RECEIVED', 0) + work['disputes'].get('IN_REVIEW', 0)}건",
              border=True)
    st.metric("정정 승인 대기", f"{work['corrections'].get('REQUESTED', 0)}건", border=True)

left, right = st.columns(2)
with left:
    shown = summary.assign(rule=summary["rule_code"].map(L.RULE))
    st.markdown("**규칙별 탐지 청구서 수**")
    fig = px.bar(shown, x="rule", y="invoices", text="invoices", color="rule", color_discrete_map=L.RULE_COLORS,
                 labels={"rule": "규칙", "invoices": "청구서 수"})
    fig.update_layout(showlegend=False)
    fig.update_traces(textfont_color=L.CHART_TEXT, marker_line_width=0)
    st.plotly_chart(fig, alt="규칙별 탐지 청구서 수 막대 그래프")
with right:
    trend = overview.monthly_trend(db, run, period)
    trend = trend.assign(rule=trend["rule_code"].map(L.RULE))
    st.markdown("**청구월별 탐지 추이**")
    fig = px.bar(trend, x="billing_month", y="invoices", color="rule", color_discrete_map=L.RULE_COLORS,
                 category_orders={"rule": list(L.RULE_COLORS), "billing_month": sorted(trend["billing_month"].unique())},
                 labels={"billing_month": "청구월", "invoices": "청구서 수", "rule": "규칙"})
    fig.update_xaxes(type="category")  # '2026-05'를 날짜로 바꾸지 않고 그대로 표시
    fig.update_layout(legend={"orientation": "h", "y": -0.3, "title": None})
    st.plotly_chart(fig, alt="청구월별 규칙별 탐지 청구서 수 누적 막대 그래프")

st.subheader("규칙별 요약")
st.dataframe(
    summary.assign(rule_code=summary["rule_code"].map(L.RULE), severity=summary["severity"].map(L.SEVERITY)),
    hide_index=True, alt="규칙별 탐지 건수와 금액 영향",
    column_config={"rule_code": "규칙", "severity": "등급", "findings": "탐지 건수", "invoices": "청구서 수",
                   "impact_amount": st.column_config.NumberColumn("금액 영향(원)", format="%+,d")})

st.subheader("고객 이의제기 없이 찾은 오류")
st.caption("고객이 문제를 제기하지 않았지만 시스템이 찾은 오류입니다. 과소 청구(R04)는 회사가 손해를 보던 건입니다.")
undisputed = overview.undisputed_errors(db, run, period)
picked = st.dataframe(
    undisputed.assign(rule_code=undisputed["rule_code"].map(L.RULE),
                      review_status=undisputed["review_status"].map(L.REVIEW)),
    hide_index=True, on_select="rerun", selection_mode="single-row", key=f"undisputed_{period[0]}_{period[1]}",
    alt="이의제기 없이 탐지된 오류 목록",
    column_config={"detection_id": "탐지", "rule_code": "규칙", "invoice_id": "청구서",
                   "impact_amount": st.column_config.NumberColumn("금액 영향(원)", format="%+,d"),
                   "review_status": "검토", "explanation": st.column_config.TextColumn("근거", width="large")})
rows = picked.selection.rows
if rows and st.button("선택한 청구서 근거 보기", icon=":material/arrow_forward:"):
    common.open_invoice(undisputed.iloc[rows[0]]["invoice_id"])

with st.container(horizontal=True):
    for title, table, counts in (("이의제기", L.DISPUTE_STATUS, work["disputes"]),
                                 ("정정", L.CORRECTION_STATUS, work["corrections"]),
                                 ("탐지 검토", L.REVIEW, work["detections"])):
        with st.container(border=True):
            st.markdown(f"**{title}**")
            st.caption(" · ".join(f"{L.name(table, k)} {v}" for k, v in sorted(counts.items())) or "없음")
