"""S7 ② 수납 규칙 R05·R06, 경고 R07, 고객 설명 문장, 전체 실행(detect_all) 테스트."""

import json
import os
import shutil
import subprocess
import sys
from dataclasses import replace
from datetime import date

import pandas as pd
import pytest
from detection_world import World

from billing_check.codes import RuleCode, Severity
from billing_check.config import PROJECT_ROOT
from billing_check.detection.data import DetectionData
from billing_check.detection.evidence import explain
from billing_check.detection.finding import Finding
from billing_check.detection.rules import r05_unpaid, r06_payment, r07_increase
from billing_check.detection.rules.r07_increase import (
    ERROR_ACCOMPANIED,
    GENUINE_USAGE,
    is_abnormal,
    previous_month_start,
)
from billing_check.detection.runner import data_from_loaded, detect_all
from billing_check.validation.loading import load_app_data

AS_OF = date(2026, 11, 20)


@pytest.fixture
def world(hand_examples):
    return World(hand_examples["rate_card"])


def data_of(world: World) -> DetectionData:
    return DetectionData(world.tables(), AS_OF)


def basic_4_4(world, month="2026-08"):
    """설계서 4.4의 정상 금액 116,600원 청구서 (8월분 → 납부기한 09-25)."""
    return world.add_invoice("BASIC", 0, month, {"API_CALL": 25000, "STORAGE": 12})


# ---------------------------------------------------------------- R05


class TestR05:
    def test_design_example_4_6_failed_auto_debit(self, world):
        iid = basic_4_4(world)
        world.add_payment(iid, "2026-09-25", 116_600, method="AUTO_DEBIT", status="FAILED")
        [f] = r05_unpaid.detect(data_of(world))
        assert (f.invoice_id, f.impact_amount, f.expected_value, f.actual_value) == (iid, -116_600, "116600", "0")
        assert (f.evidence["cause"], f.evidence["days_overdue"], f.evidence["due_date"]) == ("결제 실패 후 미납", 56, "2026-09-25")
        assert f.severity is Severity.ERROR and f.line_id is None
        assert explain(f) == ("청구 116,600원 / 납부기한 2026-09-25 / 결제 내역: 09-25 자동이체 116,600원(실패), "
                              "성공 결제 없음. 미수 116,600원, 기한 경과 56일 (결제 실패 후 미납)")

    def test_no_attempt(self, world):
        basic_4_4(world)
        [f] = r05_unpaid.detect(data_of(world))
        assert f.evidence["cause"] == "결제 시도 없음" and f.evidence["failed_payments"] == []

    def test_paid_or_pending_is_not_unpaid(self, world):
        paid = basic_4_4(world)
        world.add_payment(paid, "2026-09-20", 116_600)
        basic_4_4(world, "2026-10")  # 납부기한 11-25 → 아직 납부 대기
        assert r05_unpaid.detect(data_of(world)) == []


# ---------------------------------------------------------------- R06


class TestR06:
    def test_design_example_4_7_double_payment(self, world, example):
        src = example("4.7")["source"]
        iid = world.add_invoice(src["plan_id"], src["discount_pct"], src["usage_month"], src["usage"])
        for p in example("4.7")["payments"]:
            world.add_payment(iid, p["payment_date"], p["payment_amount"], method=p["payment_method"])
        [f] = r06_payment.detect(data_of(world))
        assert (f.impact_amount, f.expected_value, f.actual_value) == (503_167, "503167", "1006334")
        assert f.evidence["kind"] == "초과" and f.evidence["notes"] == ["이중 결제 의심"]
        assert explain(f) == ("청구 503,167원 / 성공 결제 2건(10-20 카드 503,167원(성공), 10-21 계좌이체 503,167원(성공)) "
                              "합계 1,006,334원 / 초과 503,167원, 이중 결제 의심 — 환불 대상")

    def test_short_after_due(self, world):
        iid = basic_4_4(world)
        world.add_payment(iid, "2026-09-20", 58_000, method="BANK_TRANSFER")  # floor(116,600 × 0.5 / 1000) × 1000
        [f] = r06_payment.detect(data_of(world))
        assert (f.impact_amount, f.evidence["kind"], f.evidence["days_overdue"], f.evidence["notes"]) == (-58_600, "부족", 56, [])

    def test_small_over_payment_is_not_double(self, world):
        iid = basic_4_4(world)
        world.add_payment(iid, "2026-09-20", 117_600)
        [f] = r06_payment.detect(data_of(world))
        assert (f.impact_amount, f.evidence["notes"]) == (1_000, [])
        assert "환불 또는 다음 청구 차감 대상" in explain(f)

    def test_partial_before_due_is_not_reported(self, world):
        iid = basic_4_4(world, "2026-10")
        world.add_payment(iid, "2026-11-10", 50_000)
        assert r06_payment.detect(data_of(world)) == []

    def test_failed_payment_is_not_counted(self, world):
        iid = basic_4_4(world)
        world.add_payment(iid, "2026-09-20", 116_600)
        world.add_payment(iid, "2026-09-21", 116_600, status="FAILED")
        assert r06_payment.detect(data_of(world)) == []


# ---------------------------------------------------------------- R07


class TestR07:
    def test_design_example_4_8_genuine_usage(self, world, example):
        ex = example("4.8")
        prev = ex["previous"]["source"]
        cid = "CT90001"
        world.add_invoice(prev["plan_id"], 0, prev["usage_month"], prev["usage"], contract_id=cid)
        iid = world.add_invoice(ex["source"]["plan_id"], 0, ex["source"]["usage_month"], ex["source"]["usage"], contract_id=cid)
        [f] = r07_increase.detect(data_of(world))
        ev = f.evidence
        assert (f.invoice_id, f.severity, f.impact_amount) == (iid, Severity.WARNING, 0)
        assert (ev["previous_total"], ev["current_total"]) == (209_000, 807_400)
        assert (ev["ratio_pct"], ev["increase"]) == (ex["ratio_pct_floor"], ex["increase"]) == (386, 598_400)
        assert ev["source_usage_change"]["API_CALL"]["change_pct"] == ex["api_change_pct"] == 225
        assert ev["related_errors"] == [] and ev["assessment"] == GENUINE_USAGE and ev["recalculated_matches_billed"]
        assert "청구액과 일치 → 실사용 증가 추정, 정정 불필요" in explain(f)

    def test_error_accompanied_increase(self, world, example):
        ex = example("4.3")
        cid = "CT90002"
        world.add_invoice("STANDARD", 0, "2026-07", {"API_CALL": 60000, "STORAGE": 40}, contract_id=cid)  # 7월 정상
        iid = world.add_invoice("STANDARD", 0, "2026-08", ex["source"]["usage"], contract_id=cid,
                                billed_lines=[dict(x) for x in ex["billed"]["lines"]])
        findings = detect_all(data_of(world))
        r07 = [f for f in findings if f.rule_code is RuleCode.R07]
        # (결제 행을 넣지 않았으므로 두 청구서 모두 R05 미결제도 걸린다 — 수납 규칙은 여기서 보지 않는다)
        assert {f.rule_code.value for f in findings} - {"R05"} == {"R02", "R07"}
        assert len(r07) == 1 and r07[0].invoice_id == iid
        assert r07[0].evidence["related_errors"] == ["R02"] and r07[0].evidence["assessment"] == ERROR_ACCOMPANIED
        assert "R02 오류가 함께 발견됨 → 오류 동반 증가" in r07[0].evidence["explanation"]

    @pytest.mark.parametrize(("prev", "cur", "expected"), [
        (100_000, 150_000, True),    # 정확히 150%, 증가 50,000원
        (100_000, 149_999, False),   # 150% 미만
        (100_001, 150_001, False),   # 증가액은 50,000원이지만 149.99…%
        (50_000, 99_999, False),     # 199%지만 증가액 49,999원
        (50_000, 100_000, True),     # 200%, 증가 50,000원
        (1_000_000, 1_400_000, False),  # 증가액은 크지만 140%
    ])
    def test_thresholds(self, prev, cur, expected):
        assert is_abnormal(prev, cur) is expected

    def test_no_previous_month_no_warning(self, world):
        cid = "CT90003"
        world.add_invoice("STANDARD", 0, "2026-07", {"API_CALL": 60000, "STORAGE": 40}, contract_id=cid)
        world.add_invoice("STANDARD", 0, "2026-09", {"API_CALL": 400000, "STORAGE": 40}, contract_id=cid)  # 8월 없음
        assert r07_increase.detect(data_of(world)) == []

    def test_previous_month_start(self):
        assert previous_month_start(date(2027, 1, 1)) == date(2026, 12, 1)
        assert previous_month_start(date(2026, 3, 1)) == date(2026, 2, 1)


# ---------------------------------------------------------------- 설명 문장·전체 실행


def shuffled(value):
    """DB(JSONB)는 키 순서를 보존하지 않는다 — 키 순서를 뒤집어 같은 문장이 나오는지 본다."""
    if isinstance(value, dict):
        return {k: shuffled(value[k]) for k in reversed(list(value))}
    if isinstance(value, list):
        return [shuffled(v) for v in value]
    return value


class TestExplanations:
    def test_design_sentences(self, world, example):
        ex = example("3.8")
        lines = [dict(x) for x in ex["billed"]["lines"]]
        lines[1]["rate_id"] = "R005"
        world.add_invoice("STANDARD", 10, "2026-09", ex["source"]["usage"], billed_lines=lines)
        ex = example("4.4")
        world.add_invoice("BASIC", 0, "2026-09", ex["source"]["usage"], billed_lines=[dict(x) for x in ex["billed"]["lines"]])
        world.add_invoice("PREMIUM", 5, "2026-09", example("4.5")["source"]["usage"], billed_discount_pct=15)
        by_rule = {f.rule_code.value: f.evidence["explanation"] for f in detect_all(data_of(world))
                   if f.rule_code.value in ("R01", "R03", "R04")}
        assert by_rule["R01"] == (
            "청구 기간 2026-09 API 호출 항목: 유효 요율은 R006(단가 3원, 무료 50,000건, 2026-08-01 적용)이나, "
            "실제로는 요율 R005로 단가 4원·무료 50,000건이 적용됨 — 기간 외 요율 적용. 과금 수량 132,350건. "
            "원천 데이터로 다시 계산한 금액 503,167원(청구 634,194원, 차이 +131,027원)")
        assert by_rule["R03"].startswith("API 호출 항목이 line_no 2, 4에 중복 기재(동일 수량 25,000건, 단가 5원)")
        assert "116,600원(청구 199,100원, 차이 +82,500원)" in by_rule["R03"]
        assert by_rule["R04"] == ("계약 CT00003 할인율 5%(계약 기준) / 청구 적용 15%. 할인 금액 차이 48,900원, "
                                  "부가세 포함 53,790원 과소 청구(추가 청구 대상). 재계산 금액 511,005원")

    def test_explanation_rebuilds_from_saved_evidence(self, world, example):
        ex = example("4.3")
        cid = "CT90009"
        world.add_invoice("STANDARD", 0, "2026-07", {"API_CALL": 60000, "STORAGE": 40}, contract_id=cid)
        world.add_invoice("STANDARD", 0, "2026-08", ex["source"]["usage"], contract_id=cid,
                          billed_lines=[dict(x) for x in ex["billed"]["lines"]])
        findings = detect_all(data_of(world))
        assert {"R02", "R05", "R07"} <= {f.rule_code.value for f in findings}
        for f in findings:
            saved = shuffled(json.loads(json.dumps(f.evidence, ensure_ascii=False)))  # JSONB처럼 키 순서가 바뀌어도
            assert explain(replace(f, evidence=saved)) == f.evidence["explanation"]


# ---------------------------------------------------------------- 실제 데이터 (정답 비교는 테스트에서만)


@pytest.fixture(scope="module")
def real(saved_output, pipeline_data):
    return detect_all(data_from_loaded(load_app_data(saved_output / "app_data"), pipeline_data.config.as_of_date))


@pytest.fixture(scope="module")
def labels(saved_output):
    return pd.read_csv(saved_output / "ground_truth" / "gt_invoice_labels.csv", dtype=str,
                       keep_default_na=False).set_index("invoice_id")


def by_rule(findings: list[Finding], code: str) -> list[Finding]:
    return [f for f in findings if f.rule_code.value == code]


def test_real_counts_and_order(real):
    assert {c.value: len(by_rule(real, c.value)) for c in RuleCode} == {
        "R01": 8, "R02": 12, "R03": 10, "R04": 10, "R05": 16, "R06": 12, "R07": 20}
    assert real == sorted(real, key=Finding.sort_key)
    assert all(f.evidence.get("explanation") for f in real)
    assert max(len(f.expected_value or "") for f in real) <= 50 and max(len(f.actual_value or "") for f in real) <= 50


@pytest.mark.parametrize(("code", "scenario"), [("R05", "UNPAID"), ("R06", "PAYMENT_MISMATCH")])
def test_real_collection_rules(real, labels, code, scenario):
    found = by_rule(real, code)
    assert {f.invoice_id for f in found} == set(labels.index[labels["scenario_code"] == scenario])
    for f in found:
        assert f.impact_amount == int(labels.loc[f.invoice_id, "payment_error_amount"]), f.invoice_id


def test_real_r07(real, labels):
    r07 = by_rule(real, "R07")
    genuine = {f.invoice_id for f in r07 if f.evidence["assessment"] == GENUINE_USAGE}
    accompanied = {f.invoice_id for f in r07 if f.evidence["assessment"] == ERROR_ACCOMPANIED}
    assert genuine == set(labels.index[labels["scenario_code"] == "GENUINE_SPIKE"])  # 경고 재현율 100%
    assert len(accompanied) == 10
    assert all(labels.loc[i, "is_billing_error"] == "True" for i in accompanied)  # 오류 동반 표시 100%
    assert not any(labels.loc[f.invoice_id, "scenario_code"] == "NORMAL" for f in r07)  # 정상 경고율 0%


def test_real_no_error_on_normal_invoices(real, labels):
    errors = {f.invoice_id for f in real if f.severity is Severity.ERROR}
    assert not any(labels.loc[i, "scenario_code"] in ("NORMAL", "GENUINE_SPIKE") for i in errors)
    assert len(errors) == 40 + 16 + 12


# ---------------------------------------------------------------- 명령 (파일 입력, DB 없이)


def run_script(*args):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    return subprocess.run([sys.executable, str(PROJECT_ROOT / "scripts" / "run_detection.py"), *args],
                          capture_output=True, text=True, encoding="utf-8", env=env, check=False)


def test_script_dry_run_from_files(saved_output, tmp_path):
    out = tmp_path / "output"
    shutil.copytree(saved_output / "app_data", out / "app_data")
    before = {p.name: p.read_bytes() for p in (out / "app_data").iterdir()}
    r = run_script("--dry-run", "--source", "file", "--output", str(out))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "R01 8, R02 12, R03 10, R04 10, R05 16, R06 12, R07 20" in r.stdout and "하지 않음" in r.stdout
    report = (out / "reports" / "detection_report.md").read_text(encoding="utf-8")
    assert "결과 88건" in report and "이중 결제 의심" in report and "실사용 증가 추정" in report
    assert "scenario" not in report and "gt_" not in report
    assert {p.name: p.read_bytes() for p in (out / "app_data").iterdir()} == before


def test_script_refuses_saving_file_results(tmp_path):
    r = run_script("--source", "file", "--output", str(tmp_path))
    assert r.returncode == 2 and "--dry-run" in r.stdout
