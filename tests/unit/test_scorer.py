"""S8 채점 테스트 — 가짜 탐지 결과(일부러 놓치고, 잘못 찾고, 금액을 틀림)로 지표가 손 계산과 같은지 확인한다."""

import ast
import csv
import io

import pandas as pd
import pytest

from billing_check.config import PROJECT_ROOT
from billing_check.evaluation import report
from billing_check.evaluation.scorer import Ratio, score
from billing_check.evaluation.source import EvaluationInputError, check_consistency, load_labels


@pytest.fixture(scope="module")
def labels(saved_output):
    return load_labels(saved_output / "ground_truth")


def perfect(labels: pd.DataFrame) -> pd.DataFrame:
    """정답대로 만든 '완벽한' 탐지 결과."""
    rows = []
    for iid, r in labels.iterrows():
        rule = r["expected_rule"]
        if rule in ("R01", "R02", "R03", "R04"):
            rows.append((rule, iid, "ERROR", int(r["billing_error_amount"]), []))
        elif rule in ("R05", "R06"):
            rows.append((rule, iid, "ERROR", int(r["payment_error_amount"]), []))
        elif rule == "R07":
            rows.append(("R07", iid, "WARNING", 0, []))
    return pd.DataFrame(rows, columns=["rule_code", "invoice_id", "severity", "impact_amount", "related_errors"]).assign(
        review_status="OPEN")


def ids(labels, **cond):
    mask = pd.Series(True, index=labels.index)
    for k, v in cond.items():
        mask &= labels[k] == v
    return list(labels.index[mask])


def add(df, rule, invoice_id, impact, *, severity="ERROR", related=None):
    row = pd.DataFrame([(rule, invoice_id, severity, impact, related or [], "OPEN")], columns=df.columns)
    return pd.concat([df, row], ignore_index=True)


def by_rule(ev, rule):
    return next(r for r in ev.rules if r.rule == rule)


def metric(ev, key):
    return next(m for m in ev.metrics if m.key == key)


def test_perfect_result_passes_everything(labels):
    ev = score(perfect(labels), labels)
    assert ev.passed
    assert [(r.rule, r.injected, r.detected) for r in ev.rules] == [
        ("R01", 8, 8), ("R02", 12, 12), ("R03", 10, 10), ("R04", 10, 10), ("R05", 16, 16), ("R06", 12, 12)]
    assert metric(ev, "normal_false_positive").ratio == Ratio(0, 1172)
    assert metric(ev, "billing_amount").ratio == Ratio(40, 40) and metric(ev, "payment_amount").ratio == Ratio(28, 28)
    assert metric(ev, "r07_recall").ratio == Ratio(10, 10)
    assert metric(ev, "r07_accompanied").ratio == Ratio(0, 0) and metric(ev, "r07_accompanied").passed  # 해당 없음


def test_one_miss_one_false_positive_one_wrong_amount(labels):
    det = perfect(labels)
    missed = ids(labels, expected_rule="R01")[0]
    normal = ids(labels, scenario_code="NORMAL")[0]
    wrong = ids(labels, expected_rule="R02")[0]
    det = det[det["invoice_id"] != missed]                       # ① R01 1건 놓침
    det = add(det, "R01", normal, 5_000)                         # ② 정상 청구서를 R01로 잘못 찾음
    det.loc[det["invoice_id"] == wrong, "impact_amount"] += 1    # ③ R02 금액 1원 틀림
    ev = score(det, labels)

    r01 = by_rule(ev, "R01")
    # 손 계산: 정답 8건 중 7건 찾음 / 탐지 8건(7 + 오탐 1) 중 7건 맞음 / 오탐 건은 정답 금액 0원 ≠ 5,000원
    assert (r01.recall, r01.precision, r01.amount) == (Ratio(7, 8), Ratio(7, 8), Ratio(7, 8))
    assert (r01.misses, r01.false_positives, r01.amount_mismatches) == ([missed], [normal], [normal])
    r02 = by_rule(ev, "R02")
    assert (r02.recall, r02.precision, r02.amount, r02.amount_mismatches) == (Ratio(12, 12), Ratio(12, 12), Ratio(11, 12), [wrong])
    fp = metric(ev, "normal_false_positive")
    assert (fp.ratio, fp.cases, fp.passed) == (Ratio(1, 1172), [normal], False)
    assert metric(ev, "billing_amount").ratio == Ratio(38, 40)  # 탐지 청구서 40건(−1 +1) 중 2건 틀림
    assert metric(ev, "payment_amount").passed
    assert not ev.passed
    assert by_rule(ev, "R03").passed and by_rule(ev, "R05").passed


def test_several_lines_count_as_one_invoice(labels):
    det = perfect(labels)
    first = det[det["rule_code"] == "R01"].iloc[0]
    det = add(det, "R01", first["invoice_id"], int(first["impact_amount"]))  # 같은 청구서 두 번째 줄
    r01 = by_rule(score(det, labels), "R01")
    assert (r01.detected, r01.recall, r01.precision) == (8, Ratio(8, 8), Ratio(8, 8))


def test_rule_with_no_detection(labels):
    det = perfect(labels)
    r04 = by_rule(score(det[det["rule_code"] != "R04"], labels), "R04")
    assert (r04.recall, r04.precision.text(), r04.passed) == (Ratio(0, 10), "해당 없음 (0건)", False)


class TestR07:
    def test_spike_marked_as_error_accompanied_fails_recall(self, labels):
        det = perfect(labels)
        spike = ids(labels, scenario_code="GENUINE_SPIKE")[0]
        det.loc[det["invoice_id"] == spike, "related_errors"] = pd.Series([["R02"]], index=det.index[det["invoice_id"] == spike])
        m = metric(score(det, labels), "r07_recall")
        assert (m.ratio, m.cases) == (Ratio(9, 10), [spike])

    def test_accompanied_mark(self, labels):
        det = perfect(labels)
        a, b = ids(labels, expected_rule="R02")[:2]
        det = add(det, "R07", a, 0, severity="WARNING", related=["R02"])   # 올바른 '오류 동반'
        det = add(det, "R07", b, 0, severity="WARNING")                    # 오류가 있는데 '실사용'으로 표시
        ev = score(det, labels)
        m = metric(ev, "r07_accompanied")
        assert (m.ratio, m.cases, m.passed) == (Ratio(1, 2), [b], False)
        assert by_rule(ev, "R02").passed  # R07이 함께 붙어도 R02 채점에는 영향 없음

    def test_warning_on_normal_and_unexpected_invoice(self, labels):
        det = perfect(labels)
        normal = ids(labels, scenario_code="NORMAL")[0]
        unpaid = ids(labels, expected_rule="R05")[0]
        det = add(det, "R07", normal, 0, severity="WARNING")
        det = add(det, "R07", unpaid, 0, severity="WARNING")
        ev = score(det, labels)
        assert metric(ev, "r07_normal_rate").ratio == Ratio(1, 1172)
        assert metric(ev, "normal_false_positive").passed  # 경고는 ERROR 오탐률에 넣지 않는다
        assert metric(ev, "unexpected_r07").cases == [unpaid]

    def test_error_on_spike(self, labels):
        det = add(perfect(labels), "R02", ids(labels, scenario_code="GENUINE_SPIKE")[0], 100)
        assert metric(score(det, labels), "spike_with_error").ratio == Ratio(1, 10)


def test_unknown_invoice_stops(labels):
    with pytest.raises(ValueError, match="정답에 없는"):
        score(add(perfect(labels), "R01", "INV-NOPE", 1), labels)


@pytest.mark.parametrize(("ratio", "text"), [
    (Ratio(8, 8), "8/8 (100.0%)"), (Ratio(7, 8), "7/8 (87.5%)"), (Ratio(1, 583), "1/583 (0.1%)"),
    (Ratio(0, 583), "0/583 (0.0%)"), (Ratio(0, 0), "해당 없음 (0건)"), (Ratio(2, 3), "2/3 (66.6%)"),
])
def test_ratio_text(ratio, text):
    assert ratio.text() == text


# ---------------------------------------------------------------- 입력 확인 (결정 E5)


class TestConsistency:
    def test_same_data_ok(self, labels):
        check_consistency(labels, {i: int(v) for i, v in labels["billed_total_amount"].items()})

    def test_different_invoice_list(self, labels):
        totals = {i: int(v) for i, v in labels["billed_total_amount"].items()}
        totals.pop(next(iter(totals)))
        with pytest.raises(EvaluationInputError, match="목록이 다릅니다"):
            check_consistency(labels, totals)

    def test_different_amount(self, labels):
        totals = {i: int(v) for i, v in labels["billed_total_amount"].items()}
        first = next(iter(totals))
        totals[first] += 1
        with pytest.raises(EvaluationInputError, match="청구액이 다른"):
            check_consistency(labels, totals)

    def test_missing_label_file(self, tmp_path):
        with pytest.raises(EvaluationInputError, match="정답 파일이 없습니다"):
            load_labels(tmp_path)


# ---------------------------------------------------------------- 보고서


def test_report_lists_problems_and_csv(labels):
    det = perfect(labels)
    missed = ids(labels, expected_rule="R06")[0]
    ev = score(det[det["invoice_id"] != missed], labels)
    md = report.markdown(ev, run_id="RUN-X", source="테스트", as_of="2026-11-20")
    assert f"**R06 미탐(놓친 건)** (1건): {missed}" in md and "목표 미달 있음" in md
    assert "이의제기 결론 일치: 측정 안 함" in md and "실제 기업의 오류율이 아니다" in md
    assert "테스트용 주입 6.24%" in md  # 78건 / 1,250건
    rows = list(csv.DictReader(io.StringIO(report.csv_text(ev, "RUN-X"))))
    assert len(rows) == 6 * 3 + 8
    r06 = next(r for r in rows if r["metric"] == "recall" and r["rule"] == "R06")
    assert (r06["numerator"], r06["denominator"], r06["passed"], r06["cases"]) == ("11", "12", "False", missed)
    assert "목표 모두 달성" in report.console_table(score(perfect(labels), labels), "RUN-X")


# ---------------------------------------------------------------- 모듈 경계 (결정 E8)


def _imports(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | {
        a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}


def test_only_evaluate_script_uses_evaluation():
    files = list((PROJECT_ROOT / "src").rglob("*.py")) + list((PROJECT_ROOT / "scripts").glob("*.py"))
    users = {p.relative_to(PROJECT_ROOT).as_posix() for p in files
             if "evaluation" not in p.parts and any(m.startswith("billing_check.evaluation") for m in _imports(p))}
    assert users == {"scripts/evaluate.py"}


def test_evaluation_scores_stored_results_only():
    for path in (PROJECT_ROOT / "src" / "billing_check" / "evaluation").glob("*.py"):
        bad = {m for m in _imports(path) if m.startswith(("billing_check.detection", "billing_check.generator"))}
        assert not bad, (path.name, bad)
