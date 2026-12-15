"""② 청구서 근거 — 항목별 청구값 vs 원천 재계산값, 결제 내역, 탐지 결과와 고객 안내 문장, 이의제기·정정."""

import common
import labels as L
import streamlit as st

from billing_check.detection import review
from billing_check.queries import workflow
from billing_check.queries.common import latest_run
from billing_check.queries.invoice import invoice_evidence, invoice_options

st.title("청구서 근거")
common.show_flash()
db = common.conn()
me = common.user()
run = latest_run(db)
options = invoice_options(db, run)
ids = options["invoice_id"].tolist()
rules = dict(zip(options["invoice_id"], options["rules"], strict=True))
if st.session_state.get("invoice_id") not in ids:
    st.session_state["invoice_id"] = ids[0]
invoice_id = st.selectbox("청구서", ids, key="invoice_id", help="탐지 결과가 있는 청구서가 먼저 나옵니다",
                          format_func=lambda i: i if L.missing(rules[i]) else f"{i}  [{rules[i]}]")
ev = invoice_evidence(db, common.data(), invoice_id, run)
inv = ev.invoice

st.caption(f"계약 {inv['contract_id']} · 청구 기간 {inv['billing_period_start']} ~ {inv['billing_period_end']} · "
           f"청구일 {inv['invoice_date']} · 납부기한 {inv['due_date']} · 할인율 {ev.contract['discount_pct']}%")
with st.container(horizontal=True):
    st.metric("청구액", L.won(ev.billed_total), border=True)
    st.metric("원천 재계산 금액", L.won(ev.recalculated_total), border=True)
    st.metric("차이 (청구 − 재계산)", L.signed_won(ev.impact), border=True,
              help="양수 = 과다 청구(감액 정정), 음수 = 과소 청구(추가 청구)")
    st.metric("수납 상태", L.name(L.PAYMENT_STATE, ev.payment_state["payment_state"]),
              f"수납 {L.won(ev.payment_state['paid_amount'])}", delta_color="off", delta_arrow="off", border=True)

st.subheader("항목별 비교")
money = L.MONEY
st.dataframe(ev.item_comparison.assign(charge_item=ev.item_comparison["charge_item"].map(L.ITEM)), hide_index=True,
             alt="항목별 청구 금액과 재계산 금액 비교",
             column_config={"charge_item": "항목", "billed_lines": "청구 줄 수",
                            "billed_amount": st.column_config.NumberColumn("청구 금액(원)", **money),
                            "recalculated_amount": st.column_config.NumberColumn("재계산 금액(원)", **money),
                            "difference": st.column_config.NumberColumn("차이(원)", format="%+,d")})
st.dataframe(ev.amounts.assign(name=ev.amounts["name"].map(L.AMOUNT_NAME)), hide_index=True,
             alt="청구서 합계 비교",
             column_config={"name": "구분", "billed": st.column_config.NumberColumn("청구", **money),
                            "recalculated": st.column_config.NumberColumn("재계산", **money),
                            "difference": st.column_config.NumberColumn("차이", format="%+,d")})

line_cols = {"charge_item": "항목", "rate_id": "요율", "qty": "사용량", "included_qty": "무료 제공량",
             "billable_qty": "과금 수량", "unit_price": "단가", "line_amount": st.column_config.NumberColumn("금액", **money)}
left, right = st.columns(2)
with left:
    st.markdown("**청구서에 적힌 줄**")
    st.dataframe(ev.billed_lines.assign(charge_item=ev.billed_lines["charge_item"].map(L.ITEM)), hide_index=True,
                 alt="청구 상세 줄", column_config={"line_no": "줄", **line_cols})
with right:
    st.markdown("**원천 데이터로 다시 계산한 줄**")
    st.dataframe(ev.recalculated_lines.assign(charge_item=ev.recalculated_lines["charge_item"].map(L.ITEM)),
                 hide_index=True, alt="재계산한 청구 상세 줄", column_config=line_cols)

st.subheader("탐지 결과와 고객 안내 문장")
if ev.detections.empty:
    st.info("이 청구서에는 탐지 결과가 없습니다 (청구·수납 정상).")
for d in ev.detections.to_dict("records"):
    with st.container(border=True):
        st.markdown(f"**{L.name(L.RULE, d['rule_code'])}** · {L.name(L.SEVERITY, d['severity'])} · "
                    f"금액 영향 {L.signed_won(d['impact_amount'])} · {L.name(L.REVIEW, d['review_status'])} · {d['detection_id']}")
        st.write(d["explanation"])
        det = d["detection_id"]
        if d["review_status"] == "OPEN" and review.dismiss_block(db, det) is None:
            with st.expander("확인해 보니 오류가 아닌가요?"):
                reason = st.text_input("사유", key=f"dismiss_reason_{det}", placeholder="예: 고객의 신규 서비스 출시로 사용량이 실제로 늘어남")
                if st.button("오류 아님으로 닫기", key=f"dismiss_{det}", icon=":material/check_circle:"):
                    common.run_action(lambda at, det=det, reason=reason: (
                        review.dismiss(db, det, me["staff_id"], at, reason), f"{det} 오류 아님으로 닫음")[1])
        for h in workflow.history(db, [det]).to_dict("records"):
            st.caption(f"{h['changed_at']:%Y-%m-%d %H:%M} · {h['changed_by']} {h['staff_name']} · {L.text(h['note'])}")

st.subheader("결제 내역")
st.dataframe(ev.payments.assign(payment_method=ev.payments["payment_method"].map(L.PAYMENT_METHOD),
                                payment_status=ev.payments["payment_status"].map(L.PAYMENT_STATUS)),
             hide_index=True, alt="결제 내역",
             column_config={"payment_id": "결제", "payment_date": "결제일",
                            "payment_amount": st.column_config.NumberColumn("금액(원)", **money),
                            "payment_method": "수단", "payment_status": "결과"})

left, right = st.columns(2)
with left:
    st.markdown("**이의제기**")
    st.dataframe(ev.disputes.assign(dispute_type=ev.disputes["dispute_type"].map(L.DISPUTE_TYPE),
                                    dispute_status=ev.disputes["dispute_status"].map(L.DISPUTE_STATUS)),
                 hide_index=True, alt="이 청구서의 이의제기",
                 column_config={"dispute_id": "이의제기", "received_at": "접수", "dispute_type": "유형",
                                "dispute_status": "상태", "assigned_staff_id": "담당"})
with right:
    st.markdown("**정정**")
    st.dataframe(ev.corrections.assign(correction_status=ev.corrections["correction_status"].map(L.CORRECTION_STATUS),
                                       settlement_method=ev.corrections["settlement_method"].map(L.SETTLEMENT)),
                 hide_index=True, alt="이 청구서의 정정",
                 column_config={"correction_id": "정정", "correction_status": "상태",
                                "correction_amount": st.column_config.NumberColumn("정정 금액", format="%+,d"),
                                "settlement_method": "정산", "before_total_amount": "정정 전",
                                "after_total_amount": "정정 후", "requested_by": "요청", "approved_by": "승인"})
