"""S3-d 청구 오류 주입(R01~R04)과 실사용 급증(R07) — 설계서 STEP 4, 5.4, 12.2.

입력: S3-b 기준 사용량, S3-c 정상 청구서·청구 상세·정답 초기값 (모두 읽기만 한다)
출력: 최종 원천 사용량(②), 최종 청구서·청구 상세(③), 갱신된 정답 라벨, 주입 기록(gt_injections)

| 시나리오 | 건수 | 바꾸는 곳 | 바꾸는 값 |
|---|---|---|---|
| GENUINE_SPIKE (R07) | 10 | 원천 사용량 ② + 그 달 청구서 재계산 | API 사용량 × 3~5 (실제 사건이므로 정상 금액도 바뀜) |
| RATE_ERROR (R01) | 8 | 청구 상세 API 줄 | 8월 인하 후에도 구 요율 R005(4원) 적용 |
| USAGE_ERROR (R02) | 12 | 청구 상세 billed_qty만 | ×2(중복 적재) 8건, +10~30%(부분 중복) 4건. **원천 사용량은 그대로** |
| DUPLICATE_CHARGE (R03) | 10 | 청구 상세 **새 줄 추가** | 같은 항목 줄을 IL0003751부터 한 줄 더. 기존 줄은 그대로 |
| UNDER_BILLING (R04) | 10 | 청구서 applied_discount_pct | 계약 할인율 + 10%p |

공통 규칙
- 청구서 1건에는 시나리오 1개만. 실사용 급증 계약에는 다른 시나리오를 넣지 않는다(급증 판단 기준인 전월 청구가 흔들리지 않게).
- 바꾼 값에서 파생되는 줄 금액·청구서 합계는 계산 엔진으로 다시 계산한다("잘못된 입력으로 올바르게 계산").
- 금액 영향이 0인 오류는 넣지 않는다.
- 정상(NORMAL) 청구서가 직전 달 청구액 대비 R07 기준에 걸리게 되는 후보는 고르지 않는다(정상 경고율 0% 유지).
- 모든 변경은 ChangeRecorder를 거쳐 기록된다.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date

import numpy as np
import pandas as pd

from billing_check.billing.calculator import (
    InvoiceAmount,
    LineAmount,
    price_invoice,
    price_line,
    reprice_from_source,
)
from billing_check.billing.rates import BillingPeriod, Rate
from billing_check.codes import SCENARIO_EXPECTED_RULE, USAGE_ITEMS, ChargeItem, PlanId, ScenarioCode
from billing_check.config import GenerationConfig
from billing_check.generator.changes import ChangeRecorder
from billing_check.generator.invoicing import InvoicingResult, calculation_basis
from billing_check.generator.master import MasterData
from billing_check.generator.seeds import stage_rng
from billing_check.generator.usage import is_spike

SPIKE_FACTOR = (3.0, 5.0)  # 실사용 급증 배수 (설계서 4.8)
RATE_ERROR_PLAN = PlanId.STANDARD
RATE_ERROR_OLD_RATE = "R005"  # 2026-07-31 종료된 구 요율(4원)
RATE_ERROR_FIRST_MONTH = "2026-08"  # 인하 첫 달
RATE_ERROR_MONTHS_PER_CONTRACT = 3  # 한 계약에 연속 최대 3개월
USAGE_DOUBLE_COUNT = 8  # ×2 중복 적재 건수 (나머지는 부분 중복)
USAGE_PARTIAL_RANGE = (0.10, 0.30)
USAGE_ERROR_API_SHARE = 0.75  # 사용량 오류를 API 줄에 넣을 확률 (나머지는 저장공간)
DUPLICATE_BASE_FEE_SHARE = 0.30  # 중복 청구를 기본료 줄에 넣을 확률 (나머지는 API)
UNDER_BILLING_EXTRA_PCT = 10  # 할인 과다 적용 폭 (%p)
UNDER_BILLING_MAX_CONTRACT_PCT = 10

HEADER_FIELDS = {
    "base_fee_amount": "base_fee_amount",
    "usage_fee_amount": "usage_fee_amount",
    "subtotal_amount": "subtotal_amount",
    "applied_discount_pct": "discount_pct",
    "discount_amount": "discount_amount",
    "supply_amount": "supply_amount",
    "vat_amount": "vat_amount",
    "total_amount": "total_amount",
}


class InjectionError(RuntimeError):
    """조건을 만족하는 주입 대상을 충분히 찾지 못했을 때."""


@dataclass
class InjectionResult:
    usage_records: pd.DataFrame  # ② 최종 원천 사용량 (앱 데이터)
    invoices: pd.DataFrame  # 최종 청구서 (앱 데이터)
    invoice_lines: pd.DataFrame  # ③ 최종 청구 상세 (앱 데이터)
    gt_invoice_labels: pd.DataFrame  # 정답 라벨 (시나리오·오류 금액 갱신)
    gt_injections: pd.DataFrame  # 주입 기록 (변경 전·후 값)


class _Injector:
    def __init__(self, config: GenerationConfig, master: MasterData, usage: pd.DataFrame, baseline: InvoicingResult):
        self.config = config
        self.rng: np.random.Generator = stage_rng(config.master_seed, "injection")
        self.rates = [Rate.from_record(r) for r in master.plan_rates.to_dict("records")]
        self.rate_by_id = {r.rate_id: r for r in self.rates}
        self.contracts = master.contracts.set_index("contract_id")
        self.rec = ChangeRecorder(
            {
                "usage_records": (usage, "usage_id"),
                "invoices": (baseline.invoices, "invoice_id"),
                "invoice_lines": (baseline.invoice_lines, "line_id"),
            }
        )
        self.labels = baseline.gt_invoice_labels.copy().set_index("invoice_id", drop=False)
        self.labels["expected_rule"] = self.labels["expected_rule"].astype(object)
        self.labels["calculation_basis"] = self.labels["calculation_basis"].astype(object)

        inv = baseline.invoices
        self.invoice_of = {(r.contract_id, r.billing_period_start): r.invoice_id for r in inv.itertuples(index=False)}
        self.meta = inv.set_index("invoice_id")[["contract_id", "billing_period_start"]]
        self.usage_id_of = {
            (r.contract_id, r.usage_period_start, ChargeItem(r.usage_type)): r.usage_id for r in usage.itertuples(index=False)
        }
        self.lines_of: dict[str, list[str]] = baseline.invoice_lines.groupby("invoice_id")["line_id"].apply(list).to_dict()
        self.next_line_seq = len(baseline.invoice_lines) + 1
        self.spike_contracts: set[str] = set()
        self.injection_seq = 0

    # ------------------------------------------------------------------ 조회 도우미
    def scenario(self, invoice_id: str) -> str:
        return self.labels.at[invoice_id, "scenario_code"]

    def is_free(self, invoice_id: str) -> bool:
        return self.scenario(invoice_id) == ScenarioCode.NORMAL and self.meta.at[invoice_id, "contract_id"] not in self.spike_contracts

    def neighbour(self, invoice_id: str, months: int) -> str | None:
        cid, start = self.meta.at[invoice_id, "contract_id"], self.meta.at[invoice_id, "billing_period_start"]
        y, m = start.year, start.month + months
        y, m = y + (m - 1) // 12, (m - 1) % 12 + 1
        return self.invoice_of.get((cid, date(y, m, 1)))

    def billed_total(self, invoice_id: str) -> int:
        return int(self.rec.get("invoices", invoice_id, "total_amount"))

    def line_id(self, invoice_id: str, item: ChargeItem) -> str:
        lines = self.rec.rows("invoice_lines")
        return next(lid for lid in self.lines_of[invoice_id] if lines.at[lid, "charge_item"] == item)

    def current_lines(self, invoice_id: str, override: dict[str, dict] | None = None) -> list[LineAmount]:
        override = override or {}
        lines = self.rec.rows("invoice_lines")
        out = []
        for lid in self.lines_of[invoice_id]:
            r = lines.loc[lid]
            o = override.get(lid, {})
            out.append(
                price_line(
                    ChargeItem(r["charge_item"]),
                    o.get("billed_qty", r["billed_qty"]),
                    o.get("applied_included_qty", r["applied_included_qty"]),
                    o.get("applied_unit_price", r["applied_unit_price"]),
                )
            )
        return out

    def planned_amount(self, invoice_id: str, override=None, extra=(), discount_pct=None) -> InvoiceAmount:
        pct = discount_pct if discount_pct is not None else int(self.rec.get("invoices", invoice_id, "applied_discount_pct"))
        return price_invoice([*self.current_lines(invoice_id, override), *extra], pct)

    def keeps_next_month_normal(self, invoice_id: str, new_total: int) -> bool:
        """이 청구서 금액이 바뀌어도, 다음 달 정상 청구서가 R07 기준에 걸리지 않는가."""
        nxt = self.neighbour(invoice_id, +1)
        if nxt is None or self.scenario(nxt) != ScenarioCode.NORMAL:
            return True
        return not is_spike(new_total, self.billed_total(nxt))

    # ------------------------------------------------------------------ 쓰기 도우미
    def begin(self, scenario: ScenarioCode, invoice_id: str, note: str) -> None:
        self.injection_seq += 1
        self.rec.begin(f"INJ{self.injection_seq:03d}", scenario, invoice_id, note)

    def set_line(self, line_id: str, **values) -> None:
        lines = self.rec.rows("invoice_lines")
        r = lines.loc[line_id]
        merged = {k: values.get(k, r[k]) for k in ("billed_qty", "applied_included_qty", "applied_unit_price")}
        priced = price_line(ChargeItem(r["charge_item"]), merged["billed_qty"], merged["applied_included_qty"], merged["applied_unit_price"])
        for col, val in values.items():
            self.rec.set("invoice_lines", line_id, col, val)
        self.rec.set("invoice_lines", line_id, "billable_qty", priced.billable_qty)
        self.rec.set("invoice_lines", line_id, "line_amount", priced.line_amount)

    def reprice_header(self, invoice_id: str) -> InvoiceAmount:
        amount = self.planned_amount(invoice_id)
        for col, attr in HEADER_FIELDS.items():
            self.rec.set("invoices", invoice_id, col, getattr(amount, attr))
        return amount

    def label_error(self, invoice_id: str, scenario: ScenarioCode) -> None:
        billed = self.billed_total(invoice_id)
        correct = int(self.labels.at[invoice_id, "correct_total_amount"])
        if billed == correct:
            raise InjectionError(f"{invoice_id}: 금액 영향이 0인 오류는 넣지 않습니다")
        self.labels.loc[invoice_id, ["scenario_code", "expected_rule", "is_billing_error", "billed_total_amount", "billing_error_amount"]] = [
            scenario, SCENARIO_EXPECTED_RULE[scenario], True, billed, billed - correct,
        ]

    def candidates(self, predicate=None) -> list[str]:
        ids = [iid for iid in self.labels.index if self.is_free(iid) and (predicate is None or predicate(iid))]
        return [ids[i] for i in self.rng.permutation(len(ids))]

    # ------------------------------------------------------------------ 시나리오
    def inject_genuine_spikes(self, n: int) -> None:
        """실사용 급증: 원천 사용량 자체가 늘어난 정상 청구 (설계서 4.8, 12.2 ②)."""
        picked = 0
        for iid in self.candidates(lambda i: self.neighbour(i, -1) is not None):
            if picked == n:
                break
            cid = self.meta.at[iid, "contract_id"]
            if cid in self.spike_contracts:
                continue
            start = self.meta.at[iid, "billing_period_start"]
            usage = {item: int(self.rec.get("usage_records", self.usage_id_of[(cid, start, item)], "quantity")) for item in USAGE_ITEMS}
            factor = float(self.rng.uniform(*SPIKE_FACTOR))
            new_api = int(np.rint(usage[ChargeItem.API_CALL] * factor))
            c = self.contracts.loc[cid]
            priced = reprice_from_source(PlanId(c["plan_id"]), int(c["discount_pct"]), {**usage, ChargeItem.API_CALL: new_api}, self.rates, BillingPeriod.of_month(f"{start:%Y-%m}"))
            prev = self.neighbour(iid, -1)
            if not is_spike(self.billed_total(prev), priced.amount.total_amount):
                continue
            if not self.keeps_next_month_normal(iid, priced.amount.total_amount):
                continue

            old_api = usage[ChargeItem.API_CALL]
            self.begin(ScenarioCode.GENUINE_SPIKE, iid, f"실사용 급증: API {old_api:,} → {new_api:,}건 (×{new_api / old_api:.2f}), 청구는 정상")
            self.rec.set("usage_records", self.usage_id_of[(cid, start, ChargeItem.API_CALL)], "quantity", new_api)
            self.set_line(self.line_id(iid, ChargeItem.API_CALL), billed_qty=new_api)
            amount = self.reprice_header(iid)
            assert amount == priced.amount  # 청구 = 새 원천 사용량으로 다시 계산한 정상 금액
            self.labels.loc[iid, ["scenario_code", "expected_rule", "correct_supply_amount", "correct_vat_amount", "correct_total_amount", "billed_total_amount", "calculation_basis"]] = [
                ScenarioCode.GENUINE_SPIKE, SCENARIO_EXPECTED_RULE[ScenarioCode.GENUINE_SPIKE],
                amount.supply_amount, amount.vat_amount, amount.total_amount, amount.total_amount, calculation_basis(priced),
            ]
            self.spike_contracts.add(cid)
            picked += 1
        if picked < n:
            raise InjectionError(f"실사용 급증 대상을 {picked}/{n}건만 찾았습니다")

    def inject_rate_errors(self, n: int) -> None:
        """요율 오류: 8월 단가 인하(R006, 3원) 후에도 구 요율(R005, 4원)을 계속 적용."""
        old = self.rate_by_id[RATE_ERROR_OLD_RATE]
        months = [m for m in self.config.usage_months if m >= RATE_ERROR_FIRST_MONTH]
        lengths = [RATE_ERROR_MONTHS_PER_CONTRACT] * (n // RATE_ERROR_MONTHS_PER_CONTRACT)
        if n % RATE_ERROR_MONTHS_PER_CONTRACT:
            lengths.append(n % RATE_ERROR_MONTHS_PER_CONTRACT)

        def series(cid: str, length: int) -> list[str] | None:
            ids = [self.invoice_of.get((cid, BillingPeriod.of_month(m).start)) for m in months[:length]]
            return ids if all(i is not None and self.is_free(i) for i in ids) else None

        eligible = [cid for cid in self.contracts.index if self.contracts.at[cid, "plan_id"] == RATE_ERROR_PLAN]
        eligible = [eligible[i] for i in self.rng.permutation(len(eligible))]
        for length in lengths:
            for cid in eligible:
                ids = series(cid, length)
                if ids is None:
                    continue
                plans = {}
                for iid in ids:
                    lid = self.line_id(iid, ChargeItem.API_CALL)
                    amount = self.planned_amount(iid, {lid: {"applied_unit_price": old.unit_price, "applied_included_qty": old.included_qty}})
                    plans[iid] = (lid, amount)
                if any(a.total_amount == self.billed_total(i) for i, (_, a) in plans.items()):
                    continue  # 무료 제공량 이하라 금액 영향이 없는 달이 있으면 제외
                if not all(self.keeps_next_month_normal(i, a.total_amount) for i, (_, a) in plans.items()):
                    continue
                for iid, (lid, _) in plans.items():
                    self.begin(ScenarioCode.RATE_ERROR, iid, f"{RATE_ERROR_FIRST_MONTH}-01 요율 인하(R006, 3원) 미반영 → 구 요율 {old.rate_id}({old.unit_price}원) 적용")
                    self.set_line(lid, rate_id=old.rate_id, applied_unit_price=old.unit_price, applied_included_qty=old.included_qty)
                    self.reprice_header(iid)
                    self.label_error(iid, ScenarioCode.RATE_ERROR)
                eligible.remove(cid)
                break
            else:
                raise InjectionError(f"요율 오류: 연속 {length}개월 대상 계약을 찾지 못했습니다")

    def inject_usage_errors(self, n: int) -> None:
        """사용량 오류: 청구에 쓴 사용량(③)만 바꾼다. 원천 사용량(②)은 그대로 (설계서 12.2 원칙 1)."""
        picked = 0
        for iid in self.candidates():
            if picked == n:
                break
            item = ChargeItem.API_CALL if self.rng.random() < USAGE_ERROR_API_SHARE else ChargeItem.STORAGE
            lid = self.line_id(iid, item)
            qty = int(self.rec.get("invoice_lines", lid, "billed_qty"))
            if picked < USAGE_DOUBLE_COUNT:
                new_qty, how = qty * 2, "중복 적재(×2)"
            else:
                rate = float(self.rng.uniform(*USAGE_PARTIAL_RANGE))
                new_qty = qty + math.ceil(qty * rate)
                lo, hi = USAGE_PARTIAL_RANGE
                if qty == 0 or not lo <= (new_qty - qty) / qty <= hi:
                    continue  # 사용량이 작으면 올림 때문에 +10~30% 범위를 벗어난다 → 다른 후보
                how = f"부분 중복 적재(+{(new_qty - qty) / qty:.0%})"
            amount = self.planned_amount(iid, {lid: {"billed_qty": new_qty}})
            if amount.total_amount == self.billed_total(iid) or not self.keeps_next_month_normal(iid, amount.total_amount):
                continue
            label = "API" if item == ChargeItem.API_CALL else "저장공간"
            self.begin(ScenarioCode.USAGE_ERROR, iid, f"{label} 사용량 {how}: 원천 {qty:,} → 청구 {new_qty:,}")
            self.set_line(lid, billed_qty=new_qty)
            self.reprice_header(iid)
            self.label_error(iid, ScenarioCode.USAGE_ERROR)
            picked += 1
        if picked < n:
            raise InjectionError(f"사용량 오류 대상을 {picked}/{n}건만 찾았습니다")

    def inject_duplicate_charges(self, n: int) -> None:
        """중복 청구: 같은 항목 줄을 새 줄로 하나 더 추가한다. 기존 줄은 바꾸지 않는다."""
        picked = 0
        for iid in self.candidates():
            if picked == n:
                break
            api_lid = self.line_id(iid, ChargeItem.API_CALL)
            use_base = self.rng.random() < DUPLICATE_BASE_FEE_SHARE or int(self.rec.get("invoice_lines", api_lid, "line_amount")) == 0
            src_lid = self.line_id(iid, ChargeItem.BASE_FEE) if use_base else api_lid
            src = self.rec.rows("invoice_lines").loc[src_lid]
            dup = price_line(ChargeItem(src["charge_item"]), src["billed_qty"], src["applied_included_qty"], src["applied_unit_price"])
            amount = self.planned_amount(iid, extra=[dup])
            if not self.keeps_next_month_normal(iid, amount.total_amount):
                continue
            new_lid = f"IL{self.next_line_seq:07d}"
            line_no = len(self.lines_of[iid]) + 1
            self.begin(ScenarioCode.DUPLICATE_CHARGE, iid, f"{src['charge_item']} 줄 중복 기재 (line_no {src['line_no']} → {line_no}, {new_lid} 추가)")
            self.rec.insert("invoice_lines", {**src.to_dict(), "line_id": new_lid, "line_no": line_no})
            self.lines_of[iid].append(new_lid)
            self.next_line_seq += 1
            self.reprice_header(iid)
            self.label_error(iid, ScenarioCode.DUPLICATE_CHARGE)
            picked += 1
        if picked < n:
            raise InjectionError(f"중복 청구 대상을 {picked}/{n}건만 찾았습니다")

    def inject_under_billing(self, n: int) -> None:
        """과소 청구: 계약 할인율보다 10%p 높은 할인을 적용."""
        picked = 0

        def eligible(iid: str) -> bool:
            cid = self.meta.at[iid, "contract_id"]
            return int(self.contracts.at[cid, "discount_pct"]) <= UNDER_BILLING_MAX_CONTRACT_PCT

        for iid in self.candidates(eligible):
            if picked == n:
                break
            pct = int(self.rec.get("invoices", iid, "applied_discount_pct"))
            new_pct = pct + UNDER_BILLING_EXTRA_PCT
            amount = self.planned_amount(iid, discount_pct=new_pct)
            if amount.total_amount == self.billed_total(iid) or not self.keeps_next_month_normal(iid, amount.total_amount):
                continue
            self.begin(ScenarioCode.UNDER_BILLING, iid, f"계약 할인 {pct}% → {new_pct}% 적용 (다른 프로모션 할인 오적용)")
            self.rec.set("invoices", iid, "applied_discount_pct", new_pct)
            self.reprice_header(iid)
            self.label_error(iid, ScenarioCode.UNDER_BILLING)
            picked += 1
        if picked < n:
            raise InjectionError(f"과소 청구 대상을 {picked}/{n}건만 찾았습니다")

    # ------------------------------------------------------------------ 마무리 점검
    def check_normal_invoices_have_no_spike(self) -> None:
        for iid in self.labels.index:
            if self.scenario(iid) != ScenarioCode.NORMAL:
                continue
            prev = self.neighbour(iid, -1)
            if prev is not None and is_spike(self.billed_total(prev), self.billed_total(iid)):
                raise InjectionError(f"{iid}: 정상 청구서가 R07 기준에 걸립니다(직전 {prev})")

    def result(self) -> InjectionResult:
        return InjectionResult(
            usage_records=self.rec.frame("usage_records"),
            invoices=self.rec.frame("invoices"),
            invoice_lines=self.rec.frame("invoice_lines"),
            gt_invoice_labels=self.labels.reset_index(drop=True),
            gt_injections=self.rec.change_log(),
        )


def inject_billing_scenarios(
    config: GenerationConfig, master: MasterData, usage: pd.DataFrame, baseline: InvoicingResult
) -> InjectionResult:
    """기준 데이터는 읽기만 하고, 복사본에 시나리오를 넣은 최종 데이터와 기록을 돌려준다."""
    inj = _Injector(config, master, usage, baseline)
    counts = config.scenario_counts
    inj.inject_genuine_spikes(counts[ScenarioCode.GENUINE_SPIKE])  # 먼저: 원천 사용량을 바꾸므로
    inj.inject_rate_errors(counts[ScenarioCode.RATE_ERROR])
    inj.inject_usage_errors(counts[ScenarioCode.USAGE_ERROR])
    inj.inject_duplicate_charges(counts[ScenarioCode.DUPLICATE_CHARGE])
    inj.inject_under_billing(counts[ScenarioCode.UNDER_BILLING])
    inj.check_normal_invoices_have_no_spike()
    return inj.result()
