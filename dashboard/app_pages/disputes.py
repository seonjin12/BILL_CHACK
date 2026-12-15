"""③ 이의제기 처리 — 목록, 담당자 배정·검토 시작, 진단, 정상 종결 또는 정정 요청, 정정 후 종결, 처리 이력."""

import common
import labels as L
import streamlit as st

from billing_check.corrections import service as corrections
from billing_check.disputes import service as disputes
from billing_check.disputes.diagnosis import DiagnosisError, diagnose
from billing_check.queries import workflow
from billing_check.queries.common import latest_run
from billing_check.queries.invoice import invoice_options

st.title("이의제기 처리")
common.show_flash()
db = common.conn()
me = common.user()

with st.expander("새 이의제기 접수", icon=":material/add:"):
    # 접수에 성공하면 번호를 올려 빈 양식으로 바꾼다. 거부되면 적은 내용이 그대로 남는다
    n = st.session_state.setdefault("intake_no", 0)
    with st.form(f"intake_{n}", border=False):
        new_invoice = st.selectbox("청구서 번호", invoice_options(db, latest_run(db))["invoice_id"].sort_values().tolist(),
                                   index=None, key=f"intake_invoice_{n}", placeholder="청구서 번호를 입력해 찾기")
        left, right = st.columns(2)
        new_channel = left.selectbox("접수 경로", list(L.CHANNEL), format_func=L.CHANNEL.get, key=f"intake_channel_{n}")
        new_type = right.selectbox("고객이 고른 유형", list(L.DISPUTE_TYPE), format_func=L.DISPUTE_TYPE.get, key=f"intake_type_{n}")
        new_request = st.text_area("고객 요청 내용", max_chars=disputes.MAX_REQUEST_LENGTH, key=f"intake_request_{n}")
        submitted = st.form_submit_button("접수", type="primary", icon=":material/inbox:")
    if submitted:
        def receive(at):
            if new_invoice is None:
                raise disputes.DisputeError("청구서를 선택해 주세요")
            new_id = disputes.receive(db, invoice_id=new_invoice, received_at=at, channel=new_channel,
                                      dispute_type=new_type, customer_request=new_request)
            st.session_state["dispute_id"] = new_id  # 접수한 건의 진단이 바로 보이게 한다
            st.session_state["intake_no"] = n + 1
            return f"{new_id} 접수"
        common.run_action(receive)

table = workflow.disputes_table(db)
scope = st.segmented_control("보기", ["미종결", "전체"], default="미종결", key="dispute_scope")
shown = table if scope == "전체" else table[table["dispute_status"].isin(["RECEIVED", "IN_REVIEW"])]
st.dataframe(L.blank(shown, ["assigned_staff_id", "resolved_at"]).assign(dispute_type=shown["dispute_type"].map(L.DISPUTE_TYPE),
                          dispute_status=shown["dispute_status"].map(L.DISPUTE_STATUS),
                          channel=shown["channel"].map(L.CHANNEL)),
             hide_index=True, alt="이의제기 목록",
             column_order=["dispute_id", "invoice_id", "received_at", "channel", "dispute_type", "dispute_status",
                           "assigned_staff_id", "resolved_at"],
             column_config={"dispute_id": "이의제기", "invoice_id": "청구서", "received_at": "접수", "channel": "경로",
                            "dispute_type": "고객이 고른 유형", "dispute_status": "상태", "assigned_staff_id": "담당",
                            "resolved_at": "종결"})

ids = table["dispute_id"].tolist()
if st.session_state.get("dispute_id") not in ids:
    st.session_state["dispute_id"] = (shown["dispute_id"].tolist() or ids)[0]
# 선택지 이름에 상태처럼 바뀌는 값을 넣지 않는다 — 이름이 바뀌면 Streamlit이 새 위젯으로 보고 선택을 처음으로 되돌린다
invoice_of = dict(zip(table["dispute_id"], table["invoice_id"], strict=True))
dispute_id = st.selectbox("처리할 이의제기", ids, key="dispute_id", format_func=lambda i: f"{i} · {invoice_of[i]}")
d = table.set_index("dispute_id").loc[dispute_id]
status = d["dispute_status"]

with st.container(border=True):
    st.markdown(f"**{dispute_id}** · 청구서 {d['invoice_id']} · {L.name(L.CHANNEL, d['channel'])} 접수 {d['received_at']} · "
                f"고객이 고른 유형: {L.name(L.DISPUTE_TYPE, d['dispute_type'])} · 상태: **{L.name(L.DISPUTE_STATUS, status)}** · "
                f"담당: {L.text(d['assigned_staff_id'], '미배정')}")
    st.write(d["customer_request"])
    if st.button("청구서 근거 보기", icon=":material/receipt_long:"):
        common.open_invoice(d["invoice_id"])

st.subheader("진단")
st.caption("고객이 고른 유형이 아니라 저장된 탐지 결과·원천 재계산·결제 대사로 판단합니다.")
try:
    ctx = workflow.diagnosis_context(db, common.data())
    diag = diagnose(ctx, dispute_id)
except DiagnosisError as exc:
    st.error(str(exc), title="진단할 수 없음")
    st.stop()
with st.container(horizontal=True):
    st.metric("결론", L.name(L.CONCLUSION, diag.conclusion.value), border=True)
    st.metric("사유", L.name(L.REASON, diag.reason_code) or "—", border=True)
    st.metric("정정 금액", L.signed_won(diag.correction_amount) if diag.needs_correction else "—", border=True)
    st.metric("환불 안내 금액", L.won(diag.refund_amount) if diag.refund_amount else "—", border=True)
st.info(diag.customer_message, title="고객 안내 문장")

st.subheader("처리")
disputes_corr = workflow.corrections_table(db)
disputes_corr = disputes_corr[disputes_corr["dispute_id"] == dispute_id]
if status == "RECEIVED":
    operators = workflow.staff(db)
    operators = operators[operators["role"] == "OPERATOR"]["staff_id"].tolist()
    default = operators.index(me["staff_id"]) if me["staff_id"] in operators else 0
    with st.container(horizontal=True, vertical_alignment="bottom"):
        assignee = st.selectbox("담당자", operators, index=default, key=f"assignee_{me['staff_id']}")  # 사용자를 바꾸면 기본값도 바뀌게
        if st.button("담당자 배정 · 검토 시작", type="primary", icon=":material/play_arrow:"):
            common.run_action(lambda at: (disputes.start_review(db, dispute_id, assignee, at),
                                          f"{dispute_id} 검토 시작 (담당 {assignee})")[1])
elif status == "IN_REVIEW" and not diag.needs_correction:
    summary = st.text_area("종결 요약 (고객 안내 문장)", diag.customer_message, key=f"summary_{dispute_id}", height=120)
    if st.button("정상 안내 후 종결", type="primary", icon=":material/task_alt:"):
        common.run_action(lambda at: (disputes.resolve_no_error(db, dispute_id, me["staff_id"], at, summary,
                                                                as_of_date=common.as_of(), context=ctx),
                                      f"{dispute_id} 정상 안내 후 종결")[1])
elif status == "IN_REVIEW":
    pending = disputes_corr[disputes_corr["correction_status"] == "REQUESTED"]
    approved = disputes_corr[disputes_corr["correction_status"] == "APPROVED"]
    if len(approved):
        st.success(f"정정 {approved.iloc[-1]['correction_id']} 승인됨 ({L.signed_won(approved.iloc[-1]['correction_amount'])})")
        if st.button("정정 후 종결", type="primary", icon=":material/task_alt:"):
            common.run_action(lambda at: f"{dispute_id} 정정 후 종결 (정정 "
                                         f"{disputes.resolve_with_correction(db, dispute_id, me['staff_id'], at)})")
    elif len(pending):
        st.info(f"정정 {pending.iloc[-1]['correction_id']}이(가) 승인 대기 중입니다. '정정 승인' 화면에서 승인 담당자가 처리합니다.")
    else:
        preview = corrections.preview(db, d["invoice_id"], common.data())
        st.dataframe(
            [{"구분": "정정 전", "공급가액": preview.before.supply, "부가세": preview.before.vat, "합계": preview.before.total},
             {"구분": "정정 후", "공급가액": preview.after.supply, "부가세": preview.after.vat, "합계": preview.after.total},
             {"구분": "정정 금액", "공급가액": preview.delta.supply, "부가세": preview.delta.vat, "합계": preview.delta.total}],
            hide_index=True, alt="정정 전후 금액 미리 보기",
            column_config={k: st.column_config.NumberColumn(k, **v) for k, v in L.AMOUNT_COLUMNS.items()})
        if st.button("정정 요청", type="primary", icon=":material/edit_note:"):
            common.run_action(lambda at: f"정정 요청 "
                                         f"{corrections.request_correction(db, d['invoice_id'], diag.detection_id, me['staff_id'], at, data=common.data(), dispute_id=dispute_id)}")
else:
    st.success(f"종결됨 ({d['resolved_at']}): {d['resolution_summary']}")

st.subheader("처리 이력")
hist = workflow.history(db, [dispute_id, *disputes_corr["correction_id"].tolist()])
st.dataframe(hist.assign(entity_type=hist["entity_type"].map(L.ENTITY), from_status=hist["from_status"].map(lambda s: L.name(L.STATUS, s)),
                         to_status=hist["to_status"].map(L.STATUS)),
             hide_index=True, alt="이의제기 처리 이력",
             column_config={"changed_at": "시각", "entity_type": "대상", "entity_id": "ID", "from_status": "변경 전",
                            "to_status": "변경 후", "changed_by": "처리자", "staff_name": "이름",
                            "note": st.column_config.TextColumn("메모", width="large")})
