"""S11 대시보드 — 테스트 DB에 시연 상태를 만들고 Streamlit AppTest로 화면 4개와 클릭 흐름을 확인한다.

이 파일은 시작할 때 테스트 DB를 초기화하고 다시 적재한다 (다른 통합 테스트 파일과 독립).
"""

import hashlib
import importlib.util
import os
from datetime import date, datetime

import pytest

from billing_check.config import PROJECT_ROOT
from billing_check.db.loader import export_table_csv
from billing_check.queries import invoice, overview, workflow
from billing_check.queries.common import ClockError, latest_run, next_action_time

APP = str(PROJECT_ROOT / "dashboard" / "app.py")
PAGES = ["app_pages/overview.py", "app_pages/invoice.py", "app_pages/disputes.py", "app_pages/corrections.py"]
AS_OF = date(2026, 11, 20)
ORIGINAL = ("invoices", "invoice_lines", "payments")


def prepare_demo(*args):
    spec = importlib.util.spec_from_file_location("prepare_demo", PROJECT_ROOT / "scripts" / "prepare_demo.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.main(list(args))


@pytest.fixture(scope="module")
def db(test_db):
    assert prepare_demo("--target", "test") == 0
    return test_db


@pytest.fixture
def app(db, monkeypatch):
    from streamlit.testing.v1 import AppTest

    monkeypatch.setenv("BILLING_CHECK_DASHBOARD_TARGET", "test")
    at = AppTest.from_file(APP, default_timeout=60)
    at.run()
    assert not at.exception, at.exception
    return at


def button(at, label):
    return next(b for b in at.button if b.label == label)


def choose_user(at, staff_id):
    box = at.selectbox(key="user_choice")
    index = [o.split(" ")[0] for o in box.options].index(staff_id)
    box.select_index(index).run()
    assert not at.exception, at.exception


def hashes(conn):
    return {t: hashlib.sha256(export_table_csv(conn, t)).hexdigest() for t in ORIGINAL}


# ---------------------------------------------------------------- 조회 함수


def test_queries_on_demo_state(db):
    run = latest_run(db)
    summary = overview.rule_summary(db, run).set_index("rule_code")
    assert summary["invoices"].to_dict() == {"R01": 8, "R02": 6, "R03": 5, "R04": 5, "R05": 8, "R06": 6, "R07": 9}
    assert int(summary.loc[["R01", "R02", "R03", "R04"], "impact_amount"].sum()) == 3_475_844
    assert overview.monthly_trend(db, run)["invoices"].sum() == 47
    # ERROR 38건 중 이의제기가 있는 청구서의 9건(청구 오류 8 + 이중 결제 1)을 뺀 29건
    assert len(overview.undisputed_errors(db, run)) == 38 - 9 == 29
    work = overview.workload(db, run)
    assert work["disputes"] == {"RECEIVED": 15} and work["corrections"] == {} and work["detections"] == {"OPEN": 47}
    assert len(workflow.uncorrected_errors(db, run)) == 24
    assert next_action_time(db, AS_OF) == datetime(2026, 11, 20, 9, 1)  # 탐지 09:00 다음 1분


def test_invoice_evidence_matches_recalculation(db):
    from billing_check.detection.runner import data_from_db

    ev = invoice.invoice_evidence(db, data_from_db(db, AS_OF), "INV-202610-00001", latest_run(db))
    comp = ev.item_comparison.set_index("charge_item")
    assert (comp.loc["BASE_FEE", "billed_lines"], comp.loc["BASE_FEE", "difference"]) == (2, 300_000)  # 기본료 중복 줄
    assert ev.impact == ev.billed_total - ev.recalculated_total == 280_500
    assert ev.amounts.set_index("name").loc["total", "difference"] == 280_500
    assert ev.detections["rule_code"].tolist() == ["R03"]


def test_clock_stops_at_end_of_day(db):
    db.execute("BEGIN")
    try:
        db.execute("UPDATE detection_results SET detected_at = '2026-11-20 23:59:00'")
        with pytest.raises(ClockError):
            next_action_time(db, AS_OF)
    finally:
        db.execute("ROLLBACK")


# ---------------------------------------------------------------- 화면


def test_four_pages_open(app):
    for page in PAGES:
        app.switch_page(page).run()
        assert not app.exception, (page, app.exception)
        assert len(app.title) >= 1
    titles = []
    for page in PAGES:
        app.switch_page(page).run()
        titles.append(app.main.title[0].value)
    assert titles == ["검증 현황", "청구서 근거", "이의제기 처리", "정정 승인"]


def test_click_through_correction_flow(app, db):
    """탐지 확인 → 청구서 근거 → 이의제기 진단 → 정정 요청 → 승인 → 정정 후 종결 (DSP00005, 요율 오류)."""
    before = hashes(db)
    history_before = db.execute("SELECT count(*) FROM status_history").fetchone()[0]

    app.switch_page("app_pages/invoice.py").run()
    app.selectbox(key="invoice_id").set_value("INV-202609-00102").run()
    assert not app.exception
    assert any("요율" in m.value for m in app.markdown)

    app.switch_page("app_pages/disputes.py").run()
    app.selectbox(key="dispute_id").set_value("DSP00005").run()
    assert [m.value for m in app.metric][:3] == ["정정 필요", "요율 오류", "-106,557원"]
    button(app, "담당자 배정 · 검토 시작").click().run()
    assert not app.exception and app.success, app.error
    assert db.execute("SELECT dispute_status, assigned_staff_id FROM disputes WHERE dispute_id = 'DSP00005'").fetchone() == (
        "IN_REVIEW", "S01")
    button(app, "정정 요청").click().run()
    assert app.success, [e.value for e in app.error]
    cid, amount, status = db.execute("SELECT correction_id, correction_amount, correction_status FROM corrections "
                                     "WHERE dispute_id = 'DSP00005'").fetchone()
    assert (amount, status) == (-106_557, "REQUESTED")

    # 처리 담당자는 승인할 수 없다 → 오류 메시지, DB 그대로
    app.switch_page("app_pages/corrections.py").run()
    app.selectbox(key="correction_id").set_value(cid).run()
    button(app, "승인").click().run()
    assert app.error and "APPROVER" in app.error[0].value
    assert db.execute("SELECT correction_status FROM corrections WHERE correction_id = %s", (cid,)).fetchone()[0] == "REQUESTED"

    choose_user(app, "S04")
    app.switch_page("app_pages/corrections.py").run()
    app.selectbox(key="correction_id").set_value(cid).run()
    button(app, "승인").click().run()
    assert app.success, [e.value for e in app.error]
    assert db.execute("SELECT correction_status, approved_by FROM corrections WHERE correction_id = %s",
                      (cid,)).fetchone() == ("APPROVED", "S04")

    choose_user(app, "S01")
    app.switch_page("app_pages/disputes.py").run()
    app.selectbox(key="dispute_id").set_value("DSP00005").run()
    button(app, "정정 후 종결").click().run()
    assert app.success, [e.value for e in app.error]
    assert db.execute("SELECT dispute_status FROM disputes WHERE dispute_id = 'DSP00005'").fetchone()[0] == "RESOLVED_CORRECTED"

    rows = db.execute("""SELECT entity_type, from_status, to_status, changed_by, changed_at FROM status_history
                         WHERE entity_id IN ('DSP00005', %s) OR (entity_type = 'DETECTION' AND changed_by = 'S04')
                         ORDER BY changed_at, history_id""", (cid,)).fetchall()
    assert [r[:4] for r in rows] == [
        ("DISPUTE", None, "RECEIVED", "SYSTEM"), ("DISPUTE", "RECEIVED", "IN_REVIEW", "S01"),
        ("CORRECTION", None, "REQUESTED", "S01"), ("CORRECTION", "REQUESTED", "APPROVED", "S04"),
        ("DETECTION", "OPEN", "CONFIRMED", "S04"), ("DISPUTE", "IN_REVIEW", "RESOLVED_CORRECTED", "S01")]
    times = [r[4] for r in rows[1:]]
    assert times == sorted(times) and times[0] == datetime(2026, 11, 20, 9, 1) and times[-1].date() == AS_OF
    assert db.execute("SELECT count(*) FROM status_history").fetchone()[0] == history_before + 5
    assert hashes(db) == before  # 원본 보존 (T21)


def test_click_through_normal_dispute(app, db):
    """정상 청구 이의제기(DSP00009): 검토 시작 → 진단 '청구 정상' → 정상 안내 후 종결. 정정 요청 버튼은 없다."""
    app.switch_page("app_pages/disputes.py").run()
    app.selectbox(key="dispute_id").set_value("DSP00009").run()
    assert app.metric[0].value == "청구 정상 · 계산 근거 안내"
    button(app, "담당자 배정 · 검토 시작").click().run()
    assert not any(b.label == "정정 요청" for b in app.button)
    button(app, "정상 안내 후 종결").click().run()
    assert app.success, [e.value for e in app.error]
    status, summary = db.execute("SELECT dispute_status, resolution_summary FROM disputes WHERE dispute_id = 'DSP00009'").fetchone()
    assert status == "RESOLVED_NO_ERROR" and "929,920원" in summary


def test_request_undisputed_correction(app, db):
    """이의제기 없는 청구 오류도 정정 승인 화면에서 요청할 수 있다."""
    app.switch_page("app_pages/corrections.py").run()
    app.selectbox(key="request_invoice").set_value("INV-202610-00049").run()  # 할인 과다 (+82,742원)
    button(app, "정정 요청").click().run()
    assert app.success, [e.value for e in app.error]
    row = db.execute("SELECT correction_amount, settlement_method, dispute_id FROM corrections "
                     "WHERE invoice_id = 'INV-202610-00049'").fetchone()
    assert row == (82_742, "ADDITIONAL_CHARGE", None)
    assert os.environ.get("BILLING_CHECK_DASHBOARD_TARGET") == "test"


def test_dismiss_increase_warning_on_invoice_page(app, db):
    """실제 사용량 증가인 R07 경고를 사유와 함께 닫는다. 청구 오류가 있는 청구서에는 닫기 버튼이 없다."""
    app.switch_page("app_pages/invoice.py").run()
    app.selectbox(key="invoice_id").set_value("INV-202606-00019").run()  # R02 + R07
    assert not any(b.label == "오류 아님으로 닫기" for b in app.button)
    app.selectbox(key="invoice_id").set_value("INV-202608-00028").run()  # R07만 (DET000042)
    button(app, "오류 아님으로 닫기").click().run()
    assert app.error and "사유" in app.error[0].value
    app.text_input(key="dismiss_reason_DET000042").set_value("고객 확인: 신규 서비스 출시").run()
    button(app, "오류 아님으로 닫기").click().run()
    assert not app.exception and app.success, [e.value for e in app.error]
    assert db.execute("SELECT review_status FROM detection_results WHERE detection_id = 'DET000042'").fetchone()[0] == "DISMISSED"
    assert not any(b.label == "오류 아님으로 닫기" for b in app.button)
    assert any("신규 서비스 출시" in c.value for c in app.caption)


def test_receive_dispute_then_diagnose(app, db):
    """화면에서 접수하면 그 이의제기가 선택되고 진단이 바로 보인다. 거부되면 적은 내용이 남는다."""
    app.switch_page("app_pages/disputes.py").run()
    app.selectbox(key="intake_invoice_0").set_value("INV-202608-00019")
    button(app, "접수").click().run()
    assert app.error and "요청 내용" in app.error[0].value
    assert app.selectbox(key="intake_invoice_0").value == "INV-202608-00019"
    app.text_area(key="intake_request_0").set_value("8월 요금이 계약과 다른 것 같습니다.")
    button(app, "접수").click().run()
    assert not app.exception and app.success, [e.value for e in app.error]
    assert app.selectbox(key="dispute_id").value == "DSP00016"
    assert [m.value for m in app.metric][:3] == ["정정 필요", "요율 오류", "-210,880원"]
    assert app.text_area(key="intake_request_1").value == ""


def test_assignee_follows_selected_user(app, db):
    """이의제기 화면을 연 채로 사용자를 바꾸면 담당자 기본값도 그 사람으로 바뀐다 (S13에서 찾은 문제)."""
    app.switch_page("app_pages/disputes.py").run()
    app.selectbox(key="dispute_id").set_value("DSP00012").run()

    def assignee():
        return next(s for s in app.selectbox if s.label == "담당자")

    assert assignee().value == "S01"
    choose_user(app, "S02")
    assert assignee().value == "S02"
    assignee().set_value("S03").run()  # 다른 사람을 직접 고르면 그대로 유지된다
    assert assignee().value == "S03"
    button(app, "담당자 배정 · 검토 시작").click().run()
    assert app.success, [e.value for e in app.error]
    assert db.execute("SELECT assigned_staff_id FROM disputes WHERE dispute_id = 'DSP00012'").fetchone()[0] == "S03"


def test_overview_says_what_was_checked_and_filters_invoices(app, db):
    """첫 화면: 전체 청구서를 검사한 결과임을 알리고, 조건으로 청구서를 골라 근거 화면으로 이동한다."""
    run = latest_run(db)
    rows = overview.invoice_list(db, run)
    assert len(rows) == rows["invoice_id"].nunique() == 626
    assert (rows["rules"] != "").sum() == db.execute(
        "SELECT count(DISTINCT invoice_id) FROM detection_results WHERE run_id = %s", (run,)).fetchone()[0]
    assert any("전체 청구서 626건" in m.value for m in app.markdown)
    assert app.metric[0].value == "24건 / 626건" and app.metric[2].value == "14건 / 626건"

    def invoice_box():
        return next(s for s in app.selectbox if s.label.startswith("청구서 ("))

    assert invoice_box().label == "청구서 (626건)"
    target = rows[rows["invoice_id"] == "INV-202609-00102"].iloc[0]
    app.selectbox(key="pick_customer").set_value(target["customer_id"]).run()
    app.selectbox(key="pick_month").set_value("2026-09").run()
    app.selectbox(key="pick_result").set_value("탐지 결과 있음").run()
    assert not app.exception, app.exception
    expected = rows[(rows["customer_id"] == target["customer_id"]) & (rows["billing_month"] == "2026-09") & (rows["rules"] != "")]
    assert invoice_box().label == f"청구서 ({len(expected)}건)"
    assert [o.split(" · ")[0] for o in invoice_box().options] == expected["invoice_id"].tolist()
    invoice_box().set_value("INV-202609-00102").run()
    button(app, "이 청구서 보기").click().run()
    assert not app.exception, app.exception
    assert app.title[0].value == "청구서 근거" and app.selectbox(key="invoice_id").value == "INV-202609-00102"


def test_overview_invoice_picker_without_match(app, db):
    """조건에 맞는 청구서가 없으면 오류 대신 안내를 보여 준다."""
    rows = overview.invoice_list(db, latest_run(db))
    clean_only = rows.groupby("customer_id")["rules"].agg(lambda s: (s == "").all())
    app.selectbox(key="pick_customer").set_value(clean_only[clean_only].index[0]).run()
    app.selectbox(key="pick_result").set_value("탐지 결과 있음").run()
    assert not app.exception, app.exception
    assert any("조건에 맞는 청구서가 없습니다" in i.value for i in app.info)
    assert all(b.label != "이 청구서 보기" for b in app.button)
