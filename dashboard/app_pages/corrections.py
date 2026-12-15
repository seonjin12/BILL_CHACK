"""④ 정정 승인 — 요청 목록, 정정 전후 금액, 승인·반려, 처리 이력. 이의제기 없는 청구 오류의 정정 요청도 여기서 한다."""

import common
import labels as L
import streamlit as st

from billing_check.corrections import service as corrections
from billing_check.queries import workflow
from billing_check.queries.common import latest_run

st.title("정정 승인")
common.show_flash()
db = common.conn()
me = common.user()

table = workflow.corrections_table(db)
scope = st.segmented_control("보기", ["승인 대기", "전체"], default="승인 대기", key="correction_scope")
shown = table if scope == "전체" else table[table["correction_status"] == "REQUESTED"]
money = L.MONEY
st.dataframe(L.blank(shown, ["dispute_id", "approved_by"]).assign(correction_status=shown["correction_status"].map(L.CORRECTION_STATUS),
                          settlement_method=shown["settlement_method"].map(L.SETTLEMENT),
                          reason_code=shown["reason_code"].map(L.REASON)),
             hide_index=True, alt="정정 목록",
             column_order=["correction_id", "invoice_id", "dispute_id", "reason_code", "before_total_amount",
                           "after_total_amount", "correction_amount", "settlement_method", "correction_status",
                           "requested_by", "approved_by"],
             column_config={"correction_id": "정정", "invoice_id": "청구서", "dispute_id": "이의제기", "reason_code": "사유",
                            "before_total_amount": st.column_config.NumberColumn("정정 전(원)", **money),
                            "after_total_amount": st.column_config.NumberColumn("정정 후(원)", **money),
                            "correction_amount": st.column_config.NumberColumn("정정 금액(원)", format="%+,d"),
                            "settlement_method": "정산", "correction_status": "상태", "requested_by": "요청",
                            "approved_by": "승인"})

if len(table):
    ids = table["correction_id"].tolist()
    if st.session_state.get("correction_id") not in ids:
        st.session_state["correction_id"] = (shown["correction_id"].tolist() or ids)[0]
    invoice_of = dict(zip(table["correction_id"], table["invoice_id"], strict=True))  # 바뀌지 않는 값만 이름에 넣는다
    cid = st.selectbox("정정", ids, key="correction_id", format_func=lambda i: f"{i} · {invoice_of[i]}")
    c = table.set_index("correction_id").loc[cid]
    with st.container(border=True):
        st.markdown(f"**{cid}** · 청구서 {c['invoice_id']} · 이의제기 {L.text(c['dispute_id'], '없음')} · 근거 탐지 {c['detection_id']} · "
                    f"사유 {L.name(L.REASON, c['reason_code'])} · 정산 **{L.name(L.SETTLEMENT, c['settlement_method'])}** · "
                    f"상태 **{L.name(L.CORRECTION_STATUS, c['correction_status'])}**")
        st.write(c["reason_detail"])
        st.dataframe(
            [{"구분": "정정 전", "공급가액": int(c["before_supply_amount"]), "부가세": int(c["before_vat_amount"]),
              "합계": int(c["before_total_amount"])},
             {"구분": "정정 후", "공급가액": int(c["after_supply_amount"]), "부가세": int(c["after_vat_amount"]),
              "합계": int(c["after_total_amount"])},
             {"구분": "정정 금액", "공급가액": int(c["after_supply_amount"]) - int(c["before_supply_amount"]),
              "부가세": int(c["after_vat_amount"]) - int(c["before_vat_amount"]), "합계": int(c["correction_amount"])}],
            hide_index=True, alt="정정 전후 금액",
            column_config={k: st.column_config.NumberColumn(k, **v) for k, v in L.AMOUNT_COLUMNS.items()})
        st.caption(f"요청 {c['requested_by']} · {c['requested_at']}" +
                   (f" / 처리 {c['approved_by']} · {c['processed_at']}" if not L.missing(c["approved_by"]) else ""))
        if c["correction_status"] == "REQUESTED":
            with st.container(horizontal=True, vertical_alignment="bottom"):
                if st.button("승인", type="primary", icon=":material/check:"):
                    common.run_action(lambda at: (corrections.approve(db, cid, me["staff_id"], at), f"{cid} 승인")[1])
                reason = st.text_input("반려 사유", key=f"reject_{cid}")
                if st.button("반려", icon=":material/close:"):
                    common.run_action(lambda at: (corrections.reject(db, cid, me["staff_id"], at, reason), f"{cid} 반려")[1])
        if st.button("청구서 근거 보기", icon=":material/receipt_long:", key="open_invoice_correction"):
            common.open_invoice(c["invoice_id"])
    st.subheader("처리 이력")
    hist = workflow.history(db, [cid, c["detection_id"]])
    st.dataframe(hist.assign(entity_type=hist["entity_type"].map(L.ENTITY),
                             from_status=hist["from_status"].map(lambda s: L.name(L.STATUS, s)),
                             to_status=hist["to_status"].map(L.STATUS)),
                 hide_index=True, alt="정정 처리 이력",
                 column_config={"changed_at": "시각", "entity_type": "대상", "entity_id": "ID", "from_status": "변경 전",
                                "to_status": "변경 후", "changed_by": "처리자", "staff_name": "이름",
                                "note": st.column_config.TextColumn("메모", width="large")})
else:
    st.info("아직 정정이 없습니다.")

st.subheader("이의제기 없는 청구 오류 정정 요청")
st.caption("고객이 문제를 제기하지 않았지만 청구 금액 오류(R01~R04)가 확인된 청구서입니다. 이의제기가 있는 건은 '이의제기 처리' 화면에서 요청합니다.")
run = latest_run(db)
open_errors = workflow.uncorrected_errors(db, run) if run else None
candidates = open_errors[open_errors["dispute_id"].isna()] if open_errors is not None else None
if candidates is None or candidates.empty:
    st.info("정정을 요청할 청구서가 없습니다.")
else:
    target = st.selectbox("청구서", candidates["invoice_id"].tolist(), key="request_invoice",
                          format_func=lambda i: f"{i} · {L.name(L.RULE, candidates.set_index('invoice_id').loc[i, 'rule_code'])}")
    row = candidates.set_index("invoice_id").loc[target]
    preview = corrections.preview(db, target, common.data())
    st.caption(f"정정 전 {L.won(preview.before.total)} → 정정 후 {L.won(preview.after.total)} = "
               f"정정 금액 {L.signed_won(preview.correction_amount)} (근거 탐지 {row['detection_id']})")
    if st.button("정정 요청", icon=":material/edit_note:", key="request_undisputed"):
        common.run_action(lambda at: f"정정 요청 {corrections.request_correction(db, target, row['detection_id'], me['staff_id'], at, data=common.data())}")
