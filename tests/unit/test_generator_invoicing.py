"""S3-c 정상 청구서·청구 상세·정답 초기값.

1. 건수·ID·컬럼
2. 청구 상세 구성: 청구서당 기본료·API·저장공간 3줄, 기본료도 독립된 줄 (설계서 12.1)
3. 무결성: PK·FK, 계약 기간(T08), 계약-월당 청구서 1건(T03·T09), 요율 적용 기간(T11), 날짜(T12),
   헤더 = 상세 합계(T13), 정상 청구 = 원천 재계산(T14·T15)
4. 독립 재계산: 계산 엔진(billing)을 쓰지 않는 별도 계산(Decimal)으로 1,250건 전부를 다시 계산
5. 수기 검산: 실제 생성된 청구서 5건을 계산 엔진 없이 따로 계산한 값과 비교 (fixtures/hand_check_generated.json)
6. 입력 불변: 앞 단계(S3-a·S3-b) 데이터를 고치지 않음
"""

import json
from datetime import date, datetime
from decimal import ROUND_FLOOR, Decimal
from pathlib import Path

import pandas as pd
import pytest

from billing_check.codes import ChargeItem, InvoiceStatus, ScenarioCode
from billing_check.fingerprint import frame_fingerprint
from billing_check.generator.invoicing import (
    GT_LABEL_COLUMNS,
    INVOICE_COLUMNS,
    LINE_COLUMNS,
    price_normal_invoices,
)
from billing_check.generator.master import build_master_data, contracts_active_in
from billing_check.generator.usage import generate_usage

FIXTURES = Path(__file__).parents[1] / "fixtures"
HAND_CHECK = json.loads((FIXTURES / "hand_check_generated.json").read_text(encoding="utf-8"))["invoices"]


@pytest.fixture(scope="module")
def config(pipeline_data):
    return pipeline_data.config  # 공유 생성 결과 (tests/conftest.py, S4 결정 V6)


@pytest.fixture(scope="module")
def master(pipeline_data):
    return pipeline_data.master


@pytest.fixture(scope="module")
def usage(pipeline_data):
    return pipeline_data.usage.usage


@pytest.fixture(scope="module")
def result(pipeline_data):
    return pipeline_data.baseline


@pytest.fixture(scope="module")
def invoices(result, master):
    """청구서 + 계약 정보(요금제·할인율·계약 기간)."""
    return result.invoices.merge(master.contracts, on="contract_id", how="left")


@pytest.fixture(scope="module")
def lines(result):
    return result.invoice_lines


# ---------------------------------------------------------------------------
# 1. 건수·ID·컬럼
# ---------------------------------------------------------------------------


class TestShape:
    def test_counts(self, result, config):
        assert len(result.invoices) == config.expected.invoices == 1250
        assert len(result.invoice_lines) == 1250 * 3 == 3750
        assert len(result.gt_invoice_labels) == 1250

    def test_columns_match_design(self, result):
        assert list(result.invoices.columns) == INVOICE_COLUMNS
        assert list(result.invoice_lines.columns) == LINE_COLUMNS
        assert list(result.gt_invoice_labels.columns) == GT_LABEL_COLUMNS

    def test_monthly_counts(self, result, config):
        by_month = result.invoices["billing_period_start"].map(lambda d: f"{d:%Y-%m}").value_counts().to_dict()
        assert by_month == config.expected.monthly_invoices

    def test_invoice_ids_restart_each_month(self, result):
        for start, g in result.invoices.groupby("billing_period_start"):
            assert list(g["invoice_id"]) == [f"INV-{start:%Y%m}-{i:05d}" for i in range(1, len(g) + 1)]

    def test_line_ids_are_contiguous(self, result):
        # S3-d의 중복 청구 줄은 IL0003751부터 덧붙이므로 기존 번호가 바뀌지 않는다
        assert list(result.invoice_lines["line_id"]) == [f"IL{i:07d}" for i in range(1, 3751)]

    def test_all_issued(self, result):
        assert (result.invoices["invoice_status"] == InvoiceStatus.ISSUED).all()


# ---------------------------------------------------------------------------
# 2. 청구 상세 구성 (설계서 12.1)
# ---------------------------------------------------------------------------


class TestLineComposition:
    def test_three_lines_per_invoice_one_per_item(self, lines):
        per_invoice = lines.groupby("invoice_id")["charge_item"].apply(list)
        expected = [ChargeItem.BASE_FEE, ChargeItem.API_CALL, ChargeItem.STORAGE]
        assert (per_invoice.map(lambda items: items == expected)).all()
        assert (lines.groupby("invoice_id")["line_no"].apply(list).map(lambda n: n == [1, 2, 3])).all()

    def test_base_fee_is_its_own_line(self, lines, invoices, master):
        base = lines[lines["charge_item"] == ChargeItem.BASE_FEE].merge(invoices[["invoice_id", "plan_id"]], on="invoice_id")
        assert len(base) == 1250
        assert (base["billed_qty"] == 1).all() and (base["applied_included_qty"] == 0).all()
        rate = master.plan_rates.set_index("rate_id")
        assert (base["rate_id"].map(rate["charge_item"]) == ChargeItem.BASE_FEE).all()
        assert (base["rate_id"].map(rate["plan_id"]) == base["plan_id"]).all()
        assert (base["line_amount"] == base["rate_id"].map(rate["unit_price"])).all()

    def test_usage_lines_use_source_usage(self, lines, invoices, usage):
        # 정상 청구에서는 청구에 쓴 사용량(③) = 원천 사용량(②) (설계서 12.2)
        u = lines[lines["charge_item"] != ChargeItem.BASE_FEE].merge(
            invoices[["invoice_id", "contract_id", "billing_period_start"]], on="invoice_id"
        )
        src = usage.rename(columns={"usage_type": "charge_item", "usage_period_start": "billing_period_start"})
        joined = u.merge(src, on=["contract_id", "billing_period_start", "charge_item"], how="left")
        assert joined["quantity"].notna().all()
        assert (joined["billed_qty"] == joined["quantity"]).all()


# ---------------------------------------------------------------------------
# 3. 무결성
# ---------------------------------------------------------------------------


class TestIntegrity:
    def test_primary_keys_unique(self, result):  # T01
        assert result.invoices["invoice_id"].is_unique
        assert result.invoice_lines["line_id"].is_unique
        assert result.gt_invoice_labels["invoice_id"].is_unique

    def test_foreign_keys(self, result, master):  # T04
        assert result.invoices["contract_id"].isin(master.contracts["contract_id"]).all()
        assert result.invoice_lines["invoice_id"].isin(result.invoices["invoice_id"]).all()
        assert result.invoice_lines["rate_id"].isin(master.plan_rates["rate_id"]).all()
        assert set(result.gt_invoice_labels["invoice_id"]) == set(result.invoices["invoice_id"])

    def test_one_invoice_per_contract_month(self, result):  # T03
        assert not result.invoices.duplicated(["contract_id", "billing_period_start"]).any()

    def test_every_active_contract_month_is_billed(self, result, master, config):  # T09
        for m in config.usage_months:
            start = date.fromisoformat(f"{m}-01")
            billed = set(result.invoices.loc[result.invoices["billing_period_start"] == start, "contract_id"])
            assert billed == set(contracts_active_in(master.contracts, m)["contract_id"]), m

    def test_billing_period_inside_contract(self, invoices):  # T08
        assert (invoices["contract_start_date"] <= invoices["billing_period_start"]).all()
        ends = invoices["contract_end_date"]
        assert all(e is None or pd.isna(e) or p <= e for p, e in zip(invoices["billing_period_end"], ends, strict=True))

    def test_rate_valid_for_period_and_plan(self, lines, invoices, master):  # T11
        rate = master.plan_rates.set_index("rate_id")
        j = lines.merge(invoices[["invoice_id", "plan_id", "billing_period_start", "billing_period_end"]], on="invoice_id")
        assert (j["rate_id"].map(rate["plan_id"]) == j["plan_id"]).all()
        assert (j["rate_id"].map(rate["charge_item"]) == j["charge_item"]).all()
        frm = j["rate_id"].map(rate["effective_from"])
        to = j["rate_id"].map(rate["effective_to"])
        assert (frm <= j["billing_period_start"]).all()
        assert all(t is None or pd.isna(t) or e <= t for e, t in zip(j["billing_period_end"], to, strict=True))
        assert (j["applied_unit_price"] == j["rate_id"].map(rate["unit_price"])).all()
        assert (j["applied_included_qty"] == j["rate_id"].map(rate["included_qty"])).all()

    def test_standard_api_rate_switches_in_august(self, lines, invoices):
        j = lines[lines["charge_item"] == ChargeItem.API_CALL].merge(
            invoices[["invoice_id", "plan_id", "billing_period_start"]], on="invoice_id"
        )
        std = j[j["plan_id"] == "STANDARD"]
        assert set(std.loc[std["billing_period_start"] < date(2026, 8, 1), "rate_id"]) == {"R005"}
        assert set(std.loc[std["billing_period_start"] >= date(2026, 8, 1), "rate_id"]) == {"R006"}

    def test_dates(self, result, config):  # T12
        inv = result.invoices
        for r in inv.itertuples():
            nxt = date(r.billing_period_end.year + (r.billing_period_end.month == 12), r.billing_period_end.month % 12 + 1, 1)
            assert r.invoice_date == nxt.replace(day=5)
            assert r.due_date == nxt.replace(day=25)
            assert r.issued_at == datetime.combine(r.invoice_date, datetime.min.time()).replace(hour=9)
        # 발행일은 모두 기준일 이전. 납부기한은 10월분(11-25)만 기준일 이후 → '납부 대기' 사례가 된다
        assert (inv["invoice_date"] <= config.as_of_date).all()
        after = inv.loc[inv["due_date"] > config.as_of_date, "billing_period_start"].map(lambda d: f"{d:%Y-%m}")
        assert set(after) == {"2026-10"}

    def test_line_arithmetic(self, lines):
        assert (lines["billable_qty"] == (lines["billed_qty"] - lines["applied_included_qty"]).clip(lower=0)).all()
        assert (lines["line_amount"] == lines["billable_qty"] * lines["applied_unit_price"]).all()

    def test_header_equals_sum_of_lines(self, result):  # T13
        inv = result.invoices.set_index("invoice_id")
        ln = result.invoice_lines
        base = ln[ln["charge_item"] == ChargeItem.BASE_FEE].groupby("invoice_id")["line_amount"].sum()
        use = ln[ln["charge_item"] != ChargeItem.BASE_FEE].groupby("invoice_id")["line_amount"].sum()
        assert (inv["base_fee_amount"] == base).all()
        assert (inv["usage_fee_amount"] == use).all()
        assert (inv["subtotal_amount"] == inv["base_fee_amount"] + inv["usage_fee_amount"]).all()
        assert (inv["discount_amount"] == inv["subtotal_amount"] * inv["applied_discount_pct"] // 100).all()
        assert (inv["supply_amount"] == inv["subtotal_amount"] - inv["discount_amount"]).all()
        assert (inv["vat_amount"] == inv["supply_amount"] * 10 // 100).all()
        assert (inv["total_amount"] == inv["supply_amount"] + inv["vat_amount"]).all()

    def test_discount_is_contract_discount(self, invoices):
        assert (invoices["applied_discount_pct"] == invoices["discount_pct"]).all()

    def test_amounts_are_integers(self, result):
        for col in ["base_fee_amount", "usage_fee_amount", "subtotal_amount", "discount_amount", "supply_amount", "vat_amount", "total_amount"]:
            assert pd.api.types.is_integer_dtype(result.invoices[col]), col
            assert (result.invoices[col] >= 0).all(), col


# ---------------------------------------------------------------------------
# 4. 정답 초기값 (설계서 5.7, 12.3)
# ---------------------------------------------------------------------------


class TestGroundTruthBaseline:
    def test_all_normal_before_injection(self, result):
        gt = result.gt_invoice_labels
        assert (gt["scenario_code"] == ScenarioCode.NORMAL).all()
        assert (gt["is_billing_error"] == False).all()
        assert (gt["billing_error_amount"] == 0).all()

    def test_correct_amounts_equal_invoice(self, result):
        gt = result.gt_invoice_labels.set_index("invoice_id")
        inv = result.invoices.set_index("invoice_id")
        assert (gt["correct_supply_amount"] == inv["supply_amount"]).all()
        assert (gt["correct_vat_amount"] == inv["vat_amount"]).all()
        assert (gt["correct_total_amount"] == inv["total_amount"]).all()
        assert (gt["billed_total_amount"] == inv["total_amount"]).all()

    def test_later_stage_fields_are_empty(self, result):
        # 결제(S3-e)·이의제기(S3-f) 값은 아직 정하지 않았으므로 비워 둔다 — 임의의 값으로 채우지 않는다
        gt = result.gt_invoice_labels
        for col in ["is_payment_error", "expected_paid_amount", "actual_paid_amount", "payment_error_amount", "has_dispute"]:
            assert gt[col].isna().all(), col

    def test_calculation_basis_text(self, result):
        gt = result.gt_invoice_labels.set_index("invoice_id")
        inv = result.invoices.set_index("invoice_id")
        for iid in ["INV-202605-00001", "INV-202608-00007", "INV-202610-00107"]:
            text = gt.loc[iid, "calculation_basis"]
            assert text.startswith("기본료 ")
            assert f"합계 {inv.loc[iid, 'total_amount']:,}원" in text
            assert "[요율 R" in text


# ---------------------------------------------------------------------------
# 5. 독립 재계산 — 계산 엔진을 쓰지 않는 별도 구현
# ---------------------------------------------------------------------------


def independent_total(plan: str, discount_pct: int, api: int, storage: int, start: date, rate_card: list[dict]) -> dict:
    """billing 모듈 없이 설계서 STEP 3 공식을 Decimal로 다시 구현한다."""

    def rate(item):
        found = [
            r for r in rate_card
            if r["plan_id"] == plan and r["charge_item"] == item
            and date.fromisoformat(r["effective_from"]) <= start
            and (r["effective_to"] is None or start < date.fromisoformat(r["effective_to"]))
        ]
        assert len(found) == 1
        return found[0]

    def floor(x: Decimal) -> int:
        return int(x.quantize(Decimal(1), rounding=ROUND_FLOOR))

    base = rate("BASE_FEE")["unit_price"]
    a, s = rate("API_CALL"), rate("STORAGE")
    api_fee = max(api - a["included_qty"], 0) * a["unit_price"]
    sto_fee = max(storage - s["included_qty"], 0) * s["unit_price"]
    subtotal = Decimal(base + api_fee + sto_fee)
    discount = floor(subtotal * Decimal(discount_pct) / Decimal(100))
    supply = int(subtotal) - discount
    vat = floor(Decimal(supply) * Decimal("0.1"))
    return {"subtotal": int(subtotal), "discount": discount, "supply": supply, "vat": vat, "total": supply + vat}


class TestIndependentRecalculation:
    def test_all_1250_invoices(self, invoices, usage, hand_examples):
        rate_card = hand_examples["rate_card"]  # 설계서에서 옮긴 요율표 (생성기 코드와 별개)
        u = usage.pivot_table(index=["contract_id", "usage_period_start"], columns="usage_type", values="quantity")
        mismatches = []
        for r in invoices.itertuples():
            q = u.loc[(r.contract_id, r.billing_period_start)]
            exp = independent_total(r.plan_id, int(r.discount_pct), int(q["API_CALL"]), int(q["STORAGE"]), r.billing_period_start, rate_card)
            got = {"subtotal": r.subtotal_amount, "discount": r.discount_amount, "supply": r.supply_amount, "vat": r.vat_amount, "total": r.total_amount}
            if exp != got:
                mismatches.append((r.invoice_id, exp, got))
        assert mismatches == []


# ---------------------------------------------------------------------------
# 6. 수기 검산 — 실제 생성된 청구서 5건
# ---------------------------------------------------------------------------


class TestHandCheck:
    @pytest.mark.parametrize("case", HAND_CHECK, ids=[c["invoice_id"] for c in HAND_CHECK])
    def test_generated_invoice_matches_hand_calculation(self, case, result, invoices, usage):
        inv = invoices.set_index("invoice_id").loc[case["invoice_id"]]
        assert inv["contract_id"] == case["contract_id"]
        assert inv["plan_id"] == case["plan_id"] and inv["discount_pct"] == case["discount_pct"]
        src = usage[(usage["contract_id"] == case["contract_id"]) & (usage["usage_period_start"] == inv["billing_period_start"])]
        assert src.set_index("usage_type")["quantity"].to_dict() == case["usage"]

        ln = result.invoice_lines[result.invoice_lines["invoice_id"] == case["invoice_id"]]
        assert list(ln["rate_id"]) == case["rate_ids"]
        assert list(ln["line_amount"]) == case["line_amounts"]
        for key, col in [("subtotal", "subtotal_amount"), ("discount", "discount_amount"), ("supply", "supply_amount"), ("vat", "vat_amount"), ("total", "total_amount")]:
            assert inv[col] == case[key], key


# ---------------------------------------------------------------------------
# 7. 입력 불변·재현성
# ---------------------------------------------------------------------------


class TestPreservation:
    def test_inputs_not_modified(self, config):
        master = build_master_data(config)
        usage = generate_usage(config, master).usage
        names = ["plans", "plan_rates", "staff", "customers", "contracts"]
        before = {n: frame_fingerprint(getattr(master, n)) for n in names} | {"usage": frame_fingerprint(usage)}
        price_normal_invoices(config, master, usage)
        after = {n: frame_fingerprint(getattr(master, n)) for n in names} | {"usage": frame_fingerprint(usage)}
        assert before == after

    def test_same_input_same_output(self, config, master, usage, result):
        again = price_normal_invoices(config, master, usage)
        pd.testing.assert_frame_equal(again.invoices, result.invoices)
        pd.testing.assert_frame_equal(again.invoice_lines, result.invoice_lines)
        pd.testing.assert_frame_equal(again.gt_invoice_labels, result.gt_invoice_labels)
