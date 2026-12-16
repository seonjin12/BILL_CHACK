"""S3-d 청구 오류 주입(R01~R04)·실사용 급증(R07).

T23 변경 추적 검사 (설계서 12.2)
  a. 기준 불변: 주입 전후로 기준 데이터(S3-b 사용량, S3-c 청구서·상세·정답) 지문이 같다
  b. 재구성: 기준 + 주입 기록(변경 후 값) = 최종 데이터
  c. 복원: 최종 − 주입 기록(변경 전 값으로 되돌림) = 기준 데이터
  d. 기록 누락 없음: 기준과 최종의 실제 차이 = 주입 기록에 적힌 변경
그 밖에 시나리오별 규칙, 정답 라벨, 정상 데이터 보호(R07 오탐 방지)를 확인한다.
"""

import json
from datetime import date
from itertools import pairwise
from pathlib import Path

import pandas as pd
import pytest

from billing_check.billing.calculator import reprice_from_source
from billing_check.billing.rates import BillingPeriod, Rate
from billing_check.codes import ChargeItem, PlanId, RuleCode, ScenarioCode
from billing_check.fingerprint import frame_fingerprint
from billing_check.generator.changes import (
    CHANGE_COLUMNS,
    INSERT,
    UPDATE,
    ChangeRecorder,
    apply_changes,
    as_text_frame,
    diff_cells,
    revert_changes,
)
from billing_check.generator.injection import inject_billing_scenarios
from billing_check.generator.usage import is_spike

TABLES = {"usage_records": "usage_id", "invoices": "invoice_id", "invoice_lines": "line_id"}


@pytest.fixture(scope="module")
def stages(pipeline_data):
    d = pipeline_data  # 공유 생성 결과 (S4 결정 V6)
    return {"config": d.config, "master": d.master, "usage": d.usage.usage, "baseline": d.baseline, "result": d.billing}


def baseline_fingerprints(stages) -> dict:
    return {
        "usage": frame_fingerprint(stages["usage"]),
        "invoices": frame_fingerprint(stages["baseline"].invoices),
        "lines": frame_fingerprint(stages["baseline"].invoice_lines),
        "labels": frame_fingerprint(stages["baseline"].gt_invoice_labels),
        "contracts": frame_fingerprint(stages["master"].contracts),
    }


@pytest.fixture(scope="module")
def result(stages):
    return stages["result"]


@pytest.fixture(scope="module")
def log(result):
    return result.gt_injections


@pytest.fixture(scope="module")
def baseline_tables(stages):
    return {"usage_records": stages["usage"], "invoices": stages["baseline"].invoices, "invoice_lines": stages["baseline"].invoice_lines}


@pytest.fixture(scope="module")
def final_tables(result):
    return {"usage_records": result.usage_records, "invoices": result.invoices, "invoice_lines": result.invoice_lines}


@pytest.fixture(scope="module")
def labels(result):
    return result.gt_invoice_labels.set_index("invoice_id")


def invoices_of(labels, scenario):
    return list(labels.index[labels["scenario_code"] == scenario])


# ---------------------------------------------------------------------------
# T23 변경 추적
# ---------------------------------------------------------------------------


class TestT23ChangeTracking:
    def test_a_baseline_unchanged(self, stages):
        # 주입 함수를 한 번 더 실행해, 실행 전후로 기준 데이터가 그대로인지 본다
        before = baseline_fingerprints(stages)
        inject_billing_scenarios(stages["config"], stages["master"], stages["usage"], stages["baseline"])
        assert baseline_fingerprints(stages) == before

    @pytest.mark.parametrize("table", list(TABLES))
    def test_b_baseline_plus_log_rebuilds_final(self, table, baseline_tables, final_tables, log):
        rebuilt = apply_changes(baseline_tables[table], TABLES[table], table, log)
        pd.testing.assert_frame_equal(rebuilt, as_text_frame(final_tables[table]))

    @pytest.mark.parametrize("table", list(TABLES))
    def test_c_final_minus_log_restores_baseline(self, table, baseline_tables, final_tables, log):
        restored = revert_changes(final_tables[table], TABLES[table], table, log)
        pd.testing.assert_frame_equal(restored, as_text_frame(baseline_tables[table]))

    @pytest.mark.parametrize("table", list(TABLES))
    def test_d_every_difference_is_logged(self, table, baseline_tables, final_tables, log):
        changed, inserted = diff_cells(baseline_tables[table], final_tables[table], TABLES[table])
        t = log[log["target_table"] == table]
        assert changed == {(r.target_id, r.target_column) for r in t[t["change_type"] == UPDATE].itertuples()}
        assert inserted == set(t.loc[t["change_type"] == INSERT, "target_id"])

    def test_log_format(self, log):
        assert list(log.columns) == CHANGE_COLUMNS
        assert list(log["change_seq"]) == list(range(1, len(log) + 1))
        assert (log["original_value"] != log["injected_value"]).all()  # 값이 같은 '가짜 변경'은 기록하지 않는다
        assert log["note"].str.len().min() > 0

    def test_one_injection_id_per_invoice(self, log, labels):
        per = log.groupby("injection_id")["invoice_id"].nunique()
        assert (per == 1).all()
        injected = set(log["invoice_id"])
        assert injected == set(labels.index[labels["scenario_code"] != ScenarioCode.NORMAL])
        assert log["injection_id"].nunique() == 50


class TestRecorderGuards:
    def test_recorder_requires_begin_and_rejects_duplicate_ids(self):
        df = pd.DataFrame({"id": ["A"], "v": [1]})
        rec = ChangeRecorder({"t": (df, "id")})
        with pytest.raises(RuntimeError):
            rec.set("t", "A", "v", 2)
        rec.begin("INJ001", "X", "INV", "note")
        rec.set("t", "A", "v", 1)  # 같은 값 → 기록 없음
        assert rec.changes == []
        with pytest.raises(KeyError):
            rec.insert("t", {"id": "A", "v": 3})
        assert df.loc[0, "v"] == 1  # 원본 표는 그대로


# ---------------------------------------------------------------------------
# 3계층 보존 (설계서 12.2)
# ---------------------------------------------------------------------------


class TestThreeLayers:
    def test_source_usage_changes_only_for_genuine_spike(self, log, labels):
        u = log[log["target_table"] == "usage_records"]
        assert set(u["scenario_code"]) == {ScenarioCode.GENUINE_SPIKE}
        assert len(u) == 10 and (u["target_column"] == "quantity").all()

    def test_usage_error_leaves_source_usage_untouched(self, result, labels, stages):
        # R02 청구서: 청구 사용량(③) ≠ 원천 사용량(②), 그리고 원천은 기준(①)과 같다
        inv = result.invoices.set_index("invoice_id")
        lines = result.invoice_lines
        base_u = stages["usage"].set_index(["contract_id", "usage_period_start", "usage_type"])["quantity"]
        final_u = result.usage_records.set_index(["contract_id", "usage_period_start", "usage_type"])["quantity"]
        for iid in invoices_of(labels, ScenarioCode.USAGE_ERROR):
            key_base = (inv.at[iid, "contract_id"], inv.at[iid, "billing_period_start"])
            ln = lines[(lines["invoice_id"] == iid) & (lines["charge_item"] != ChargeItem.BASE_FEE)]
            diffs = [r for r in ln.itertuples() if r.billed_qty != final_u[(*key_base, r.charge_item)]]
            assert len(diffs) == 1
            assert final_u[(*key_base, diffs[0].charge_item)] == base_u[(*key_base, diffs[0].charge_item)]

    def test_existing_lines_keep_ids_duplicates_appended(self, result, stages):
        base_ids = list(stages["baseline"].invoice_lines["line_id"])
        final_ids = list(result.invoice_lines["line_id"])
        assert final_ids[:3750] == base_ids
        assert final_ids[3750:] == [f"IL{i:07d}" for i in range(3751, 3761)]
        assert len(result.invoice_lines) == 3760


# ---------------------------------------------------------------------------
# 시나리오별 규칙
# ---------------------------------------------------------------------------


class TestScenarioCounts:
    def test_counts_match_config(self, labels, stages):
        counts = labels["scenario_code"].value_counts().to_dict()
        for scenario, n in stages["config"].scenario_counts.items():
            if scenario in (ScenarioCode.UNPAID, ScenarioCode.PAYMENT_MISMATCH):
                assert scenario not in counts  # 결제 시나리오는 S3-e
            else:
                assert counts[scenario] == n, scenario
        assert counts[ScenarioCode.NORMAL] == 1250 - 50

    def test_spike_contracts_have_no_other_scenario(self, labels, result):
        inv = result.invoices.set_index("invoice_id")["contract_id"]
        spike_contracts = set(inv[invoices_of(labels, ScenarioCode.GENUINE_SPIKE)])
        other = labels[(labels["scenario_code"] != ScenarioCode.NORMAL) & (labels["scenario_code"] != ScenarioCode.GENUINE_SPIKE)]
        assert not spike_contracts & set(inv[other.index])


class TestRateError:
    def test_old_rate_applied_from_august_on_standard(self, labels, result, stages):
        ids = invoices_of(labels, ScenarioCode.RATE_ERROR)
        inv = result.invoices.set_index("invoice_id")
        plan = stages["master"].contracts.set_index("contract_id")["plan_id"]
        ln = result.invoice_lines[(result.invoice_lines["invoice_id"].isin(ids)) & (result.invoice_lines["charge_item"] == ChargeItem.API_CALL)]
        assert (ln["rate_id"] == "R005").all() and (ln["applied_unit_price"] == 4).all()
        assert all(inv.at[i, "billing_period_start"] >= date(2026, 8, 1) for i in ids)
        assert all(plan[inv.at[i, "contract_id"]] == PlanId.STANDARD for i in ids)

    def test_three_contracts_consecutive_months(self, labels, result):
        inv = result.invoices.set_index("invoice_id")
        by_contract = inv.loc[invoices_of(labels, ScenarioCode.RATE_ERROR)].groupby("contract_id")["billing_period_start"].apply(sorted)
        assert sorted(len(v) for v in by_contract) == [2, 3, 3]
        for months in by_contract:
            assert months[0] == date(2026, 8, 1)
            assert all((b.month - a.month) == 1 for a, b in pairwise(months))


class TestUsageError:
    def test_eight_doubled_four_partial(self, log):
        notes = log[log["scenario_code"] == ScenarioCode.USAGE_ERROR].drop_duplicates("injection_id")["note"]
        assert notes.str.contains("×2").sum() == 8
        partial = notes[notes.str.contains("부분 중복")]
        assert len(partial) == 4
        pct = partial.str.extract(r"\+(\d+)%")[0].astype(int)
        assert pct.between(10, 30).all()


class TestDuplicateCharge:
    def test_duplicate_line_is_copy_of_existing_item(self, labels, result):
        lines = result.invoice_lines
        for iid in invoices_of(labels, ScenarioCode.DUPLICATE_CHARGE):
            ln = lines[lines["invoice_id"] == iid]
            assert list(ln["line_no"]) == [1, 2, 3, 4]
            dup = ln[ln["line_no"] == 4].iloc[0]
            orig = ln[(ln["charge_item"] == dup["charge_item"]) & (ln["line_no"] != 4)].iloc[0]
            cols = ["charge_item", "rate_id", "billed_qty", "applied_included_qty", "billable_qty", "applied_unit_price", "line_amount"]
            assert dup[cols].tolist() == orig[cols].tolist()
            assert dup["line_amount"] > 0


class TestUnderBilling:
    def test_discount_is_contract_plus_10(self, labels, result, stages):
        inv = result.invoices.set_index("invoice_id")
        disc = stages["master"].contracts.set_index("contract_id")["discount_pct"]
        for iid in invoices_of(labels, ScenarioCode.UNDER_BILLING):
            assert inv.at[iid, "applied_discount_pct"] == disc[inv.at[iid, "contract_id"]] + 10


# ---------------------------------------------------------------------------
# 정답 라벨과 금액
# ---------------------------------------------------------------------------


class TestLabels:
    def test_expected_rules(self, labels):
        expected = {
            ScenarioCode.RATE_ERROR: RuleCode.R01, ScenarioCode.USAGE_ERROR: RuleCode.R02,
            ScenarioCode.DUPLICATE_CHARGE: RuleCode.R03, ScenarioCode.UNDER_BILLING: RuleCode.R04,
            ScenarioCode.GENUINE_SPIKE: RuleCode.R07,
        }
        for scenario, rule in expected.items():
            assert (labels.loc[labels["scenario_code"] == scenario, "expected_rule"] == rule).all()
        assert labels.loc[labels["scenario_code"] == ScenarioCode.NORMAL, "expected_rule"].isna().all()

    def test_error_flags_and_directions(self, labels):
        errors = labels[labels["is_billing_error"] == True]
        assert set(errors["scenario_code"]) == {ScenarioCode.RATE_ERROR, ScenarioCode.USAGE_ERROR, ScenarioCode.DUPLICATE_CHARGE, ScenarioCode.UNDER_BILLING}
        assert len(errors) == 40
        over = errors[errors["scenario_code"] != ScenarioCode.UNDER_BILLING]
        assert (over["billing_error_amount"] > 0).all()  # R01~R03 과다
        assert (errors.loc[errors["scenario_code"] == ScenarioCode.UNDER_BILLING, "billing_error_amount"] < 0).all()  # R04 과소
        assert (labels.loc[labels["is_billing_error"] == False, "billing_error_amount"] == 0).all()

    def test_billed_and_error_amounts(self, labels, result):
        inv = result.invoices.set_index("invoice_id")
        assert (labels["billed_total_amount"] == inv["total_amount"]).all()
        assert (labels["billing_error_amount"] == labels["billed_total_amount"] - labels["correct_total_amount"]).all()

    def test_correct_amount_equals_reprice_from_final_source(self, labels, result, stages):
        # T15: 정상 금액 = 최종 원천 사용량(②)으로 다시 계산한 값 (급증 청구서는 늘어난 사용량 기준)
        rates = [Rate.from_record(r) for r in stages["master"].plan_rates.to_dict("records")]
        c = stages["master"].contracts.set_index("contract_id")
        u = result.usage_records.pivot_table(index=["contract_id", "usage_period_start"], columns="usage_type", values="quantity")
        for r in result.invoices.itertuples():
            q = u.loc[(r.contract_id, r.billing_period_start)]
            priced = reprice_from_source(
                PlanId(c.at[r.contract_id, "plan_id"]), int(c.at[r.contract_id, "discount_pct"]),
                {ChargeItem.API_CALL: int(q["API_CALL"]), ChargeItem.STORAGE: int(q["STORAGE"])}, rates,
                BillingPeriod.of_month(f"{r.billing_period_start:%Y-%m}"),
            )
            assert labels.at[r.invoice_id, "correct_total_amount"] == priced.amount.total_amount, r.invoice_id
            assert labels.at[r.invoice_id, "correct_supply_amount"] == priced.amount.supply_amount
            assert labels.at[r.invoice_id, "correct_vat_amount"] == priced.amount.vat_amount

    def test_spike_labels_and_basis(self, labels):
        spikes = labels.loc[invoices_of(labels, ScenarioCode.GENUINE_SPIKE)]
        assert (spikes["is_billing_error"] == False).all()
        assert (spikes["billing_error_amount"] == 0).all()
        for r in spikes.itertuples():
            assert f"합계 {r.correct_total_amount:,}원" in r.calculation_basis

    def test_payment_and_dispute_fields_still_empty(self, labels):
        for col in ["is_payment_error", "expected_paid_amount", "actual_paid_amount", "payment_error_amount", "has_dispute"]:
            assert labels[col].isna().all(), col


# ---------------------------------------------------------------------------
# 최종 데이터 무결성과 R07 오탐 방지
# ---------------------------------------------------------------------------


class TestFinalIntegrity:
    def test_header_still_equals_sum_of_lines(self, result):
        # 오류가 들어간 청구서도 '잘못된 입력으로 올바르게 계산'되어 내부 산수는 맞아야 한다(설계서 5.4)
        inv = result.invoices.set_index("invoice_id")
        ln = result.invoice_lines
        ln = ln.assign(line_amount=ln["billable_qty"] * ln["applied_unit_price"])
        assert (ln["line_amount"] == result.invoice_lines["line_amount"]).all()
        base = ln[ln["charge_item"] == ChargeItem.BASE_FEE].groupby("invoice_id")["line_amount"].sum()
        use = ln[ln["charge_item"] != ChargeItem.BASE_FEE].groupby("invoice_id")["line_amount"].sum()
        assert (inv["base_fee_amount"] == base).all() and (inv["usage_fee_amount"] == use).all()
        assert (inv["discount_amount"] == inv["subtotal_amount"] * inv["applied_discount_pct"] // 100).all()
        assert (inv["vat_amount"] == inv["supply_amount"] * 10 // 100).all()
        assert (inv["total_amount"] == inv["supply_amount"] + inv["vat_amount"]).all()

    def test_spikes_trigger_r07_and_normals_do_not(self, result, labels):
        inv = result.invoices.sort_values(["contract_id", "billing_period_start"])
        flagged = set()
        for _, g in inv.groupby("contract_id"):
            for a, b in pairwise(g.itertuples()):
                if is_spike(a.total_amount, b.total_amount):
                    flagged.add(b.invoice_id)
        scen = labels["scenario_code"]
        assert set(invoices_of(labels, ScenarioCode.GENUINE_SPIKE)) <= flagged  # 급증 10건 모두 경고
        assert not flagged & set(scen.index[scen == ScenarioCode.NORMAL])  # 정상 청구서 경고 0건
        assert flagged <= set(scen.index[scen != ScenarioCode.NORMAL])  # 경고는 시나리오 청구서에만

    def test_counts(self, result):
        assert (len(result.usage_records), len(result.invoices), len(result.invoice_lines)) == (2500, 1250, 3760)


class TestReproducibility:
    def test_same_input_same_output(self, stages, result):
        again = inject_billing_scenarios(stages["config"], stages["master"], stages["usage"], stages["baseline"])
        for name in ["usage_records", "invoices", "invoice_lines", "gt_invoice_labels", "gt_injections"]:
            assert frame_fingerprint(getattr(again, name)) == frame_fingerprint(getattr(result, name)), name

    def test_insert_payload_is_full_row(self, log, result):
        ins = log[log["change_type"] == INSERT]
        assert len(ins) == 10
        for r in ins.itertuples():
            row = json.loads(r.injected_value)
            assert set(row) == set(result.invoice_lines.columns) and row["line_id"] == r.target_id


# ---------------------------------------------------------------------------
# 수기 검산 — 시나리오마다 실제 주입된 청구서 1건
# ---------------------------------------------------------------------------

HAND_CHECK = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "hand_check_injected.json").read_text(encoding="utf-8")
)["invoices"]


@pytest.mark.parametrize("case", HAND_CHECK, ids=[c["scenario"] for c in HAND_CHECK])
def test_injected_invoice_matches_hand_calculation(case, labels, result):
    lab = labels.loc[case["invoice_id"]]
    assert lab["scenario_code"] == case["scenario"]
    assert lab["correct_total_amount"] == case["correct_total"]
    assert lab["billed_total_amount"] == case["billed_total"]
    assert lab["billing_error_amount"] == case["error_amount"]
    assert result.invoices.set_index("invoice_id").at[case["invoice_id"], "total_amount"] == case["billed_total"]
    if "previous_total" in case:
        inv = result.invoices.set_index("invoice_id")
        cid, start = inv.at[case["invoice_id"], "contract_id"], inv.at[case["invoice_id"], "billing_period_start"]
        prev = inv[(inv["contract_id"] == cid) & (inv["billing_period_start"] < start)].sort_values("billing_period_start").iloc[-1]
        assert prev["total_amount"] == case["previous_total"]
        assert is_spike(case["previous_total"], case["billed_total"])
