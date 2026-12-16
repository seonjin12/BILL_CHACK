"""S7 ① 공통 틀과 청구 규칙 R01~R04 테스트.

규칙마다 "정상이면 0건, 오류면 1건 + 설계서 예시와 같은 금액". 마지막에 실제 데이터로 확인한다
(정답 비교는 이 테스트에서만 하고, 탐지 코드는 정답을 받지 않는다).
"""

import ast
import json
from datetime import date

import pandas as pd
import pytest
from detection_world import World

from billing_check.codes import Direction, FindingType, RuleCode, Severity
from billing_check.config import PROJECT_ROOT
from billing_check.detection.data import DetectionData, DetectionInputError
from billing_check.detection.finding import Finding
from billing_check.detection.rules import r01_rate, r02_usage, r03_duplicate, r04_discount
from billing_check.validation.loading import load_app_data

AS_OF = date(2026, 11, 20)
BILLING_RULES = {"R01": r01_rate.detect, "R02": r02_usage.detect, "R03": r03_duplicate.detect, "R04": r04_discount.detect}


def run_all(world: World) -> dict[str, list[Finding]]:
    data = DetectionData(world.tables(), AS_OF)
    return {code: detect(data) for code, detect in BILLING_RULES.items()}


def only(results: dict[str, list[Finding]], code: str) -> Finding:
    others = {k: len(v) for k, v in results.items() if k != code and v}
    assert not others, f"{code} 외에 걸린 규칙: {others}"
    assert len(results[code]) == 1, results[code]
    return results[code][0]


@pytest.fixture
def world(hand_examples):
    return World(hand_examples["rate_card"])


def billed_lines(example_billed):
    return [dict(x) for x in example_billed["lines"]]


# ---------------------------------------------------------------- 정상 → 0건


def test_normal_invoice_has_no_findings(world, example):
    src = example("3.3")["source"]
    iid = world.add_invoice(src["plan_id"], src["discount_pct"], src["usage_month"], src["usage"])
    results = run_all(world)
    assert all(not v for v in results.values())
    view = DetectionData(world.tables(), AS_OF).views[iid]
    assert (view.billed_total, view.recalculated_total, view.impact) == (503_167, 503_167, 0)


# ---------------------------------------------------------------- R01


class TestR01:
    def test_design_example_3_8(self, world, example):
        ex = example("3.8")
        src = ex["source"]
        lines = billed_lines(ex["billed"])
        lines[1]["rate_id"] = "R005"  # 인하 전 요율(4원)이 남아 있었다
        iid = world.add_invoice(src["plan_id"], src["discount_pct"], src["usage_month"], src["usage"], billed_lines=lines)
        f = only(run_all(world), "R01")
        assert (f.invoice_id, f.line_id, f.expected_value, f.actual_value) == (iid, world.lines_of(iid)[1]["line_id"], "3", "4")
        assert f.impact_amount == ex["impact_amount"] == 131_027
        assert (f.finding_type, f.severity) == (FindingType.RATE_MISMATCH, Severity.ERROR)
        ev = f.evidence
        assert ev["billed_total"] == 634_194 and ev["recalculated_total"] == 503_167
        assert ev["effective_rate"]["rate_id"] == "R006" and ev["applied_rate"]["rate_id"] == "R005"
        assert ev["mismatched_fields"] == ["rate_id", "unit_price"]
        assert ev["out_of_period_rate"] is True and ev["notes"] == ["기간 외 요율 적용"]
        assert ev["billable_qty"] == 132_350

    def test_wrong_price_with_correct_rate_id_is_not_out_of_period(self, world, example):
        src = example("3.8")["source"]
        lines = billed_lines(example("3.8")["billed"])
        lines[1]["rate_id"] = "R006"  # 요율 번호는 맞는데 단가만 4원
        world.add_invoice(src["plan_id"], src["discount_pct"], src["usage_month"], src["usage"], billed_lines=lines)
        f = only(run_all(world), "R01")
        assert f.evidence["mismatched_fields"] == ["unit_price"] and f.evidence["out_of_period_rate"] is False
        assert f.evidence["notes"] == []

    def test_included_qty_mismatch(self, world, example):
        src = example("3.3")["source"]
        lines = [{"charge_item": "BASE_FEE", "qty": 1, "included_qty": 0, "unit_price": 100000},
                 {"charge_item": "API_CALL", "qty": 182350, "included_qty": 40000, "unit_price": 3, "rate_id": "R006"},
                 {"charge_item": "STORAGE", "qty": 78, "included_qty": 50, "unit_price": 400}]
        world.add_invoice(src["plan_id"], src["discount_pct"], src["usage_month"], src["usage"], billed_lines=lines)
        f = only(run_all(world), "R01")
        assert (f.expected_value, f.actual_value, f.evidence["mismatched_fields"]) == ("50000", "40000", ["included_qty"])
        # 무료 제공량 1만 건 덜 적용 → 할인 전 538,250 − 할인 53,825 = 공급 484,425 + 부가세 48,442 = 532,867
        assert f.impact_amount == 532_867 - 503_167 == 29_700

    def test_july_old_rate_is_correct(self, world):
        # 2026-07 청구는 R005(4원)가 유효한 요율 → 오류 아님 (설계서 3.6 예시)
        world.add_invoice("STANDARD", 0, "2026-07", {"API_CALL": 90000, "STORAGE": 10})
        assert all(not v for v in run_all(world).values())


# ---------------------------------------------------------------- R02


class TestR02:
    def test_design_example_4_3_doubled(self, world, example):
        ex = example("4.3")
        src = ex["source"]
        iid = world.add_invoice(src["plan_id"], src["discount_pct"], src["usage_month"], src["usage"],
                                billed_lines=billed_lines(ex["billed"]))
        f = only(run_all(world), "R02")
        assert (f.line_id, f.expected_value, f.actual_value) == (world.lines_of(iid)[1]["line_id"], "95000", "190000")
        assert f.impact_amount == ex["impact_amount"] == 313_500
        assert f.evidence["notes"] == ["중복 적재 의심"] and f.evidence["qty_difference"] == 95_000
        assert f.evidence["usage_id"] and f.evidence["collected_at"]

    def test_partial_overcount_has_no_double_note(self, world):
        lines = [{"charge_item": "BASE_FEE", "qty": 1, "included_qty": 0, "unit_price": 100000},
                 {"charge_item": "API_CALL", "qty": 114000, "included_qty": 50000, "unit_price": 3},  # +20%
                 {"charge_item": "STORAGE", "qty": 40, "included_qty": 50, "unit_price": 400}]
        world.add_invoice("STANDARD", 0, "2026-08", {"API_CALL": 95000, "STORAGE": 40}, billed_lines=lines)
        f = only(run_all(world), "R02")
        assert f.evidence["notes"] == [] and f.impact_amount == 19_000 * 3 * 11 // 10

    def test_mismatch_without_money_effect_is_still_reported(self, world):
        # 무료 제공량 안의 차이(40 → 45GB)는 금액 영향 0원이지만 사용량이 다른 것은 기록한다
        lines = [{"charge_item": "BASE_FEE", "qty": 1, "included_qty": 0, "unit_price": 100000},
                 {"charge_item": "API_CALL", "qty": 95000, "included_qty": 50000, "unit_price": 3},
                 {"charge_item": "STORAGE", "qty": 45, "included_qty": 50, "unit_price": 400}]
        world.add_invoice("STANDARD", 0, "2026-08", {"API_CALL": 95000, "STORAGE": 40}, billed_lines=lines)
        f = only(run_all(world), "R02")
        assert (f.expected_value, f.actual_value, f.impact_amount) == ("40", "45", 0)


# ---------------------------------------------------------------- R03


class TestR03:
    def test_design_example_4_4(self, world, example):
        ex = example("4.4")
        src = ex["source"]
        iid = world.add_invoice(src["plan_id"], src["discount_pct"], src["usage_month"], src["usage"],
                                billed_lines=billed_lines(ex["billed"]))
        f = only(run_all(world), "R03")  # 중복 줄은 각각 맞으므로 R01·R02에는 걸리지 않는다 (설계서 3.9)
        lines = world.lines_of(iid)
        assert (f.line_id, f.expected_value, f.actual_value) == (lines[3]["line_id"], "1", "2")
        assert f.impact_amount == ex["impact_amount"] == 82_500
        assert f.evidence["line_nos"] == [2, 4] and f.evidence["same_qty_and_price"] is True
        assert f.evidence["billed_total"] == 199_100 and f.evidence["recalculated_total"] == 116_600

    def test_partial_duplicate_is_noted_and_r02_also_fires(self, world, example):
        ex = example("4.4")
        src = ex["source"]
        lines = billed_lines(ex["billed"])
        lines[3]["qty"] = 20000  # 중복 줄의 수량이 다르다
        world.add_invoice(src["plan_id"], src["discount_pct"], src["usage_month"], src["usage"], billed_lines=lines)
        results = run_all(world)
        assert [f.evidence["notes"] for f in results["R03"]] == [["부분 중복"]]
        assert [(f.expected_value, f.actual_value) for f in results["R02"]] == [("25000", "20000")]
        assert results["R02"][0].impact_amount == results["R03"][0].impact_amount  # 청구서당 한 번 계산한 같은 값


# ---------------------------------------------------------------- R04


class TestR04:
    def test_design_example_4_5_under_billing(self, world, example):
        ex = example("4.5")
        src = ex["source"]
        world.add_invoice(src["plan_id"], src["discount_pct"], src["usage_month"], src["usage"], billed_discount_pct=15)
        f = only(run_all(world), "R04")
        assert (f.line_id, f.expected_value, f.actual_value) == (None, "5", "15")
        assert f.impact_amount == ex["impact_amount"] == -53_790
        assert f.evidence["direction"] == Direction.UNDER.value
        assert f.evidence["discount_difference"] == ex["discount_difference"] == 48_900
        assert f.evidence["billed_total"] == 457_215 and f.evidence["recalculated_total"] == 511_005

    def test_lower_discount_is_over_billing(self, world, example):
        src = example("4.5")["source"]
        world.add_invoice(src["plan_id"], src["discount_pct"], src["usage_month"], src["usage"], billed_discount_pct=0)
        f = only(run_all(world), "R04")
        assert f.impact_amount > 0 and f.evidence["direction"] == Direction.OVER.value


# ---------------------------------------------------------------- 공통 틀


class TestFramework:
    def test_findings_sorted_and_evidence_is_json(self, world, example):
        for _ in range(2):
            ex = example("4.3")
            world.add_invoice("STANDARD", 0, "2026-08", ex["source"]["usage"], billed_lines=billed_lines(ex["billed"]))
        findings = run_all(world)["R02"]
        assert [f.invoice_id for f in findings] == sorted(f.invoice_id for f in findings)
        for f in findings:
            json.dumps(f.evidence, ensure_ascii=False)

    def test_only_input_tables_are_kept(self, world, example):
        src = example("3.3")["source"]
        world.add_invoice(src["plan_id"], src["discount_pct"], src["usage_month"], src["usage"])
        tables = world.tables() | {"gt_invoice_labels": pd.DataFrame(), "disputes": pd.DataFrame()}
        data = DetectionData(tables, AS_OF)
        assert set(data.tables) == {"contracts", "plan_rates", "usage_records", "invoices", "invoice_lines", "payments"}

    def test_missing_table_stops(self, world):
        tables = world.tables()
        del tables["usage_records"]
        with pytest.raises(DetectionInputError, match="usage_records"):
            DetectionData(tables, AS_OF)

    def test_missing_source_usage_stops(self, world):
        world.add_invoice("STANDARD", 0, "2026-08", {"API_CALL": 95000, "STORAGE": 40})
        world.rows["usage_records"] = [r for r in world.rows["usage_records"] if r["usage_type"] != "STORAGE"]
        with pytest.raises(DetectionInputError, match="원천 사용량"):
            r01_rate.detect(DetectionData(world.tables(), AS_OF))

    def test_no_effective_rate_stops(self, world):
        world.add_invoice("BASIC", 0, "2026-08", {"API_CALL": 1, "STORAGE": 1})
        world.rows["plan_rates"] = [r for r in world.rows["plan_rates"] if r["rate_id"] != "R002"]
        world.rows["invoice_lines"] = [r for r in world.rows["invoice_lines"] if r["rate_id"] != "R002"]
        with pytest.raises(DetectionInputError, match="유효 요율"):
            r01_rate.detect(DetectionData(world.tables(), AS_OF))

    def test_finding_validation(self):
        with pytest.raises(ValueError, match="line_id"):
            Finding(RuleCode.R01, "INV-1", 0)
        with pytest.raises(TypeError):
            Finding(RuleCode.R04, "INV-1", 1.5)
        with pytest.raises(ValueError, match="경고"):
            Finding(RuleCode.R07, "INV-1", 100)

    def test_rules_are_pure_and_read_no_ground_truth(self):
        folder = PROJECT_ROOT / "src" / "billing_check" / "detection"
        for path in [folder / "data.py", folder / "finding.py", *sorted((folder / "rules").glob("*.py"))]:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            mods = {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | {
                a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
            bad = {m for m in mods if m.startswith(("billing_check.db", "psycopg", "sqlalchemy", "billing_check.generator",
                                                    "billing_check.evaluation"))}
            assert not bad, (path.name, bad)


# ---------------------------------------------------------------- 실제 데이터


SCENARIO = {"R01": "RATE_ERROR", "R02": "USAGE_ERROR", "R03": "DUPLICATE_CHARGE", "R04": "UNDER_BILLING"}


@pytest.fixture(scope="module")
def real(saved_output, pipeline_data):
    data = DetectionData(load_app_data(saved_output / "app_data").tables, pipeline_data.config.as_of_date)
    return data, {code: detect(data) for code, detect in BILLING_RULES.items()}


@pytest.fixture(scope="module")
def labels(saved_output):
    # 정답은 이 테스트(채점 쪽)에서만 읽는다
    return pd.read_csv(saved_output / "ground_truth" / "gt_invoice_labels.csv", dtype=str,
                       keep_default_na=False).set_index("invoice_id")


def test_real_counts(real):
    _, results = real
    assert {k: len(v) for k, v in results.items()} == {"R01": 8, "R02": 12, "R03": 10, "R04": 10}


@pytest.mark.parametrize("code", list(SCENARIO))
def test_real_recall_precision_and_amount(real, labels, code):
    _, results = real
    found = {f.invoice_id for f in results[code]}
    truth = set(labels.index[labels["scenario_code"] == SCENARIO[code]])
    assert found == truth  # 재현율·정밀도 100%
    for f in results[code]:
        assert f.impact_amount == int(labels.loc[f.invoice_id, "billing_error_amount"]), f.invoice_id


def test_real_no_false_positive_and_exact_recalculation(real, labels):
    data, results = real
    flagged = {f.invoice_id for v in results.values() for f in v}
    billing_errors = set(labels.index[labels["is_billing_error"] == "True"])
    assert flagged == billing_errors and len(billing_errors) == 40
    for iid, view in data.views.items():  # 오류가 없는 청구서는 재계산 금액이 1원도 다르지 않다
        if iid not in billing_errors:
            assert view.impact == 0, iid


def test_real_evidence_is_json(real):
    _, results = real
    for findings in results.values():
        for f in findings:
            json.dumps(f.evidence, ensure_ascii=False)
