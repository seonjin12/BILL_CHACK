"""S3-f 이의제기 15건 + 접수 이력 + 정답(has_dispute, gt_dispute_expectations).

설계서 STEP 2 ⑩·⑬, 5.6 / review_log "S3-f 확정 계획"

- 배분: 요율 3, 사용량 3, 중복 2, 이중 결제 1, 실사용 급증 3, 정상 3 (과소 청구·미결제 0)
- 접수 일시(KST, 시간대 표시 없음): 2026-07-01 ~ 기준일 전날이면서 청구일 다음 날 ~ 90일 이내, 평일·공휴일 제외, 09:00 ≤ 시각 < 18:00.
  이중 결제 문의는 두 번째 결제일 다음 날 이후
- ID: 접수 일시 오름차순, 같으면 청구서 ID 오름차순
- 고객 문장에는 고객이 알 수 있는 사실(청구서 금액·수량·단가, 결제 내역, 자기 사용량)만 넣는다
- 정답 표 gt_dispute_expectations는 정답 폴더 전용(평가·채점용):
  정정 금액 = 정상 − 청구(감액이면 음수), 환불 금액 = 초과 수납액(양수). 둘은 섞지 않는다
- 이의제기는 기존 데이터를 바꾸지 않는 '새 데이터'라 gt_injections에 넣지 않는다. 앞 단계 표는 읽기만 한다
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

import numpy as np
import pandas as pd

from billing_check.codes import (
    SYSTEM_STAFF_ID,
    ChargeItem,
    DisputeChannel,
    DisputeStatus,
    DisputeType,
    EntityType,
    PaymentState,
    PaymentStatus,
    ReasonCode,
    ScenarioCode,
)
from billing_check.config import GenerationConfig
from billing_check.generator.injection import InjectionResult
from billing_check.generator.payments import PaymentResult
from billing_check.generator.seeds import stage_rng

DISPUTE_COLUMNS = [
    "dispute_id", "invoice_id", "received_at", "channel", "dispute_type", "customer_request",
    "dispute_status", "assigned_staff_id", "resolved_at", "resolution_summary",
]
HISTORY_COLUMNS = ["history_id", "entity_type", "entity_id", "from_status", "to_status", "changed_by", "changed_at", "note"]
EXPECTATION_COLUMNS = [
    "dispute_id", "invoice_id", "scenario_code", "expected_conclusion", "expected_reason_code",
    "expected_correction_amount", "expected_refund_amount", "expected_explanation",
]

# 기대 결론 (정답 전용 값 — 업무 코드는 이 값을 참조하지 않는다)
CORRECTION_REQUIRED = "CORRECTION_REQUIRED"
OVERPAYMENT_REFUND = "OVERPAYMENT_REFUND"
NO_BILLING_ERROR = "NO_BILLING_ERROR"

CHANNEL_WEIGHTS = {DisputeChannel.EMAIL: 0.5, DisputeChannel.PORTAL: 0.3, DisputeChannel.PHONE: 0.2}  # F3
BUSINESS_START, BUSINESS_MINUTES = time(9, 0), 9 * 60  # 09:00 ≤ 시각 < 18:00
RECEIVED_FROM = date(2026, 7, 1)  # 오래 방치된 접수 건이 생기지 않게 최근 접수만 만든다
RECEIVE_WITHIN_DAYS = 90  # 청구일부터 접수까지 최대 일수
NORMAL_MIN_INCREASE_PCT = 10  # F4: 정상 청구 '금액 과다' 문의 대상 — 전월보다 10% 이상 늘어난 청구서
NORMAL_MIN_INCREASE_KRW = 10_000

# 시나리오 → (고객이 고르는 유형 목록(건수만큼 순서대로), 기대 결론, 정정 사유)
PLAN: dict[ScenarioCode, tuple[list[DisputeType], str, ReasonCode | None]] = {
    ScenarioCode.RATE_ERROR: ([DisputeType.RATE_DOUBT] * 3, CORRECTION_REQUIRED, ReasonCode.RATE_ERROR),
    ScenarioCode.USAGE_ERROR: ([DisputeType.USAGE_DOUBT, DisputeType.USAGE_DOUBT, DisputeType.AMOUNT_HIGH], CORRECTION_REQUIRED, ReasonCode.USAGE_ERROR),
    ScenarioCode.DUPLICATE_CHARGE: ([DisputeType.DUPLICATE] * 2, CORRECTION_REQUIRED, ReasonCode.DUPLICATE_CHARGE),
    ScenarioCode.PAYMENT_MISMATCH: ([DisputeType.PAYMENT], OVERPAYMENT_REFUND, None),
    ScenarioCode.GENUINE_SPIKE: ([DisputeType.AMOUNT_HIGH] * 3, NO_BILLING_ERROR, None),
    ScenarioCode.NORMAL: ([DisputeType.AMOUNT_HIGH, DisputeType.AMOUNT_HIGH, DisputeType.OTHER], NO_BILLING_ERROR, None),
}

ITEM_KR = {ChargeItem.BASE_FEE: "기본료", ChargeItem.API_CALL: "API 호출", ChargeItem.STORAGE: "저장공간"}
UNIT_KR = {ChargeItem.API_CALL: "건", ChargeItem.STORAGE: "GB"}
UNIT_WITH_RO = {ChargeItem.API_CALL: "건으로", ChargeItem.STORAGE: "GB로"}  # 조사 '(으)로'를 단위에 맞게
METHOD_KR = {"BANK_TRANSFER": "계좌이체", "CARD": "카드", "AUTO_DEBIT": "자동이체"}  # 모두 모음으로 끝나 조사는 '로'


class DisputeGenerationError(RuntimeError):
    """조건을 만족하는 이의제기 대상을 찾지 못했을 때."""


@dataclass
class DisputeResult:
    disputes: pd.DataFrame  # 앱 데이터
    status_history: pd.DataFrame  # 앱 데이터 (접수 이력)
    gt_invoice_labels: pd.DataFrame  # has_dispute가 채워진 정답 라벨
    gt_dispute_expectations: pd.DataFrame  # 이의제기별 기대 결론 (정답 폴더 전용)


def business_days(first: date, last: date, holidays: dict[date, str]) -> list[date]:
    """first ~ last(포함) 중 평일이면서 공휴일이 아닌 날."""
    days, d = [], first
    while d <= last:
        if d.isoweekday() <= 5 and d not in holidays:
            days.append(d)
        d += timedelta(days=1)
    return days


class _DisputeMaker:
    def __init__(self, config: GenerationConfig, billing: InjectionResult, payments: PaymentResult, holidays: dict[date, str]):
        self.config = config
        self.rng: np.random.Generator = stage_rng(config.master_seed, "disputes")
        self.holidays = holidays
        self.last_day = config.as_of_date - timedelta(days=1)  # 기준일 전날
        self.inv = billing.invoices.set_index("invoice_id")
        self.lines = billing.invoice_lines
        self.usage = billing.usage_records.set_index(["contract_id", "usage_period_start", "usage_type"])["quantity"]
        self.pay = payments.payments
        self.labels = payments.gt_invoice_labels.set_index("invoice_id")
        logs = pd.concat([billing.gt_injections, payments.gt_injections])  # 청구 주입 + 수납 주입 기록
        self.notes = logs.drop_duplicates("invoice_id").set_index("invoice_id")["note"]
        self.prev_of = self._previous_invoices()
        self.used: set[str] = set()
        self.rows: list[dict] = []

    def _previous_invoices(self) -> dict[str, str]:
        inv = self.inv.reset_index().sort_values(["contract_id", "billing_period_start"])
        prev = inv.groupby("contract_id")["invoice_id"].shift(1)
        return {i: p for i, p in zip(inv["invoice_id"], prev, strict=True) if isinstance(p, str)}

    # ------------------------------------------------------------------ 접수 가능일
    def _success_payments(self, invoice_id: str) -> pd.DataFrame:
        p = self.pay[(self.pay["invoice_id"] == invoice_id) & (self.pay["payment_status"] == PaymentStatus.SUCCESS)]
        return p.sort_values(["payment_date", "payment_id"])

    def receivable_days(self, invoice_id: str, scenario: ScenarioCode) -> list[date]:
        earliest = self.inv.at[invoice_id, "invoice_date"] + timedelta(days=1)
        if scenario == ScenarioCode.PAYMENT_MISMATCH:
            earliest = max(earliest, self._success_payments(invoice_id)["payment_date"].iloc[-1] + timedelta(days=1))
        earliest = max(earliest, RECEIVED_FROM)
        latest = min(self.last_day, self.inv.at[invoice_id, "invoice_date"] + timedelta(days=RECEIVE_WITHIN_DAYS))
        return business_days(earliest, latest, self.holidays)

    # ------------------------------------------------------------------ 후보
    def candidates(self, scenario: ScenarioCode, dispute_type: DisputeType) -> list[str]:
        lab = self.labels
        ids = list(lab.index[lab["scenario_code"] == scenario])
        if scenario == ScenarioCode.PAYMENT_MISMATCH:
            ids = [i for i in ids if lab.at[i, "expected_payment_state"] == PaymentState.OVER]  # 이중 결제만
        if scenario == ScenarioCode.NORMAL and dispute_type == DisputeType.AMOUNT_HIGH:
            ids = [i for i in ids if self._noticeable_increase(i)]
        ids = [i for i in ids if i not in self.used and self.receivable_days(i, scenario)]
        return [ids[k] for k in self.rng.permutation(len(ids))]

    def _noticeable_increase(self, invoice_id: str) -> bool:
        prev = self.prev_of.get(invoice_id)
        if prev is None:
            return False
        cur, before = int(self.inv.at[invoice_id, "total_amount"]), int(self.inv.at[prev, "total_amount"])
        return cur - before >= NORMAL_MIN_INCREASE_KRW and (cur - before) * 100 >= before * NORMAL_MIN_INCREASE_PCT

    # ------------------------------------------------------------------ 고객 문장 (고객이 아는 사실만)
    def customer_request(self, invoice_id: str, scenario: ScenarioCode, dispute_type: DisputeType) -> str:
        inv = self.inv.loc[invoice_id]
        month = f"{inv['billing_period_start'].month}월분"
        total = int(inv["total_amount"])
        lines = self.lines[self.lines["invoice_id"] == invoice_id]

        if scenario == ScenarioCode.RATE_ERROR:
            price = int(lines.loc[lines["charge_item"] == ChargeItem.API_CALL, "applied_unit_price"].iloc[0])
            return (f"{month} 청구서에 API 호출 단가가 {price}원으로 적혀 있습니다. 8월부터 API 단가가 3원으로 "
                    "인하된다고 안내받았는데 반영되지 않은 것 같습니다. 확인 부탁드립니다.")
        if scenario == ScenarioCode.USAGE_ERROR and dispute_type == DisputeType.USAGE_DOUBT:
            src_qty = {item: int(self.usage[(inv["contract_id"], inv["billing_period_start"], item)]) for item in UNIT_KR}
            line = next(r for r in lines.itertuples() if r.charge_item in UNIT_KR and r.billed_qty != src_qty[r.charge_item])
            item, own = ChargeItem(line.charge_item), src_qty[line.charge_item]
            approx = f"{round(own, -3):,}" if item == ChargeItem.API_CALL else f"{own:,}"
            return (f"{month} 청구서의 {ITEM_KR[item]} 사용량이 {line.billed_qty:,}{UNIT_WITH_RO[item]} 적혀 있는데, "
                    f"저희 내부 집계로는 약 {approx}{UNIT_KR[item]}입니다. 사용량 확인 부탁드립니다.")
        if scenario == ScenarioCode.USAGE_ERROR:
            return (f"{month} 청구 금액이 {total:,}원으로 평소보다 많이 나왔습니다. "
                    "사용량이 크게 늘어난 기억이 없는데 확인 부탁드립니다.")
        if scenario == ScenarioCode.DUPLICATE_CHARGE:
            dup = lines.groupby("charge_item").filter(lambda g: len(g) > 1)
            item, amount = ChargeItem(dup["charge_item"].iloc[0]), int(dup["line_amount"].iloc[0])
            return (f"{month} 청구서에 {ITEM_KR[item]} 항목이 두 번 적혀 있습니다({amount:,}원 × 2). "
                    "중복 청구가 아닌지 확인 부탁드립니다.")
        if scenario == ScenarioCode.PAYMENT_MISMATCH:
            first, second = (r for _, r in self._success_payments(invoice_id).iterrows())
            d1, d2 = first["payment_date"], second["payment_date"]
            return (f"{month} 청구 금액 {int(first['payment_amount']):,}원을 {d1.month}월 {d1.day}일에 "
                    f"{METHOD_KR[first['payment_method']]}로 결제했는데, {d2.month}월 {d2.day}일에 "
                    f"{METHOD_KR[second['payment_method']]}로 같은 금액이 한 번 더 결제되었습니다. 확인 후 환불 부탁드립니다.")
        if dispute_type == DisputeType.OTHER:
            base = int(inv["base_fee_amount"])
            return (f"{month} 청구서의 기본료 {base:,}원이 어떤 기준으로 정해지는지, "
                    "할인과 부가세는 어떻게 계산되는지 설명 부탁드립니다.")
        prev_total = int(self.inv.at[self.prev_of[invoice_id], "total_amount"])  # 실사용 급증·정상 '금액 과다'
        return (f"{month} 청구액이 {total:,}원으로 지난달 {prev_total:,}원보다 크게 늘었습니다. "
                "청구에 오류가 없는지 확인 부탁드립니다.")

    # ------------------------------------------------------------------ 정답
    def expectation(self, invoice_id: str, scenario: ScenarioCode, conclusion: str, reason: ReasonCode | None) -> dict:
        lab = self.labels.loc[invoice_id]
        correction = -int(lab["billing_error_amount"]) if conclusion == CORRECTION_REQUIRED else 0  # 정상 − 청구
        refund = int(lab["payment_error_amount"]) if conclusion == OVERPAYMENT_REFUND else 0  # 초과 수납액
        if conclusion == CORRECTION_REQUIRED:
            explanation = f"{self.notes[invoice_id]} → 정상 {int(lab['correct_total_amount']):,}원으로 정정 ({correction:,}원)"
        elif conclusion == OVERPAYMENT_REFUND:
            explanation = f"청구 금액은 정상. {self.notes[invoice_id]} → 초과 수납 {refund:,}원 환불"
        elif scenario == ScenarioCode.GENUINE_SPIKE:
            explanation = f"{self.notes[invoice_id]} — 원천 사용량 기준 재계산 결과와 청구액 일치"
        else:
            explanation = f"정상 청구. 계산 근거: {lab['calculation_basis']}"
        return {
            "invoice_id": invoice_id,
            "scenario_code": scenario,
            "expected_conclusion": conclusion,
            "expected_reason_code": reason,
            "expected_correction_amount": correction,
            "expected_refund_amount": refund,
            "expected_explanation": explanation,
        }

    # ------------------------------------------------------------------ 생성
    def make(self) -> None:
        counts = self.config.dispute_counts
        for scenario, (types, conclusion, reason) in PLAN.items():
            n = counts.get(scenario, 0)
            if n != len(types):
                raise DisputeGenerationError(f"{scenario}: 설정 건수 {n}과 유형 배정 {len(types)}건이 다릅니다")
            for dispute_type in types:
                pool = self.candidates(scenario, dispute_type)
                if not pool:
                    raise DisputeGenerationError(f"{scenario}/{dispute_type}: 이의제기 대상 청구서가 없습니다")
                iid = pool[0]
                days = self.receivable_days(iid, scenario)
                day = days[int(self.rng.integers(0, len(days)))]
                minute = int(self.rng.integers(0, BUSINESS_MINUTES))
                channels, weights = list(CHANNEL_WEIGHTS), list(CHANNEL_WEIGHTS.values())
                self.rows.append(
                    {
                        "received_at": datetime.combine(day, BUSINESS_START) + timedelta(minutes=minute),
                        "channel": DisputeChannel(channels[int(self.rng.choice(len(channels), p=weights))]),
                        "dispute_type": dispute_type,
                        "customer_request": self.customer_request(iid, scenario, dispute_type),
                        **self.expectation(iid, scenario, conclusion, reason),
                    }
                )
                self.used.add(iid)
        for scenario in (ScenarioCode.UNDER_BILLING, ScenarioCode.UNPAID):
            if counts.get(scenario, 0):
                raise DisputeGenerationError(f"{scenario}에는 이의제기를 만들지 않습니다(설계서 5.6)")

    def result(self) -> DisputeResult:
        df = pd.DataFrame(self.rows).sort_values(["received_at", "invoice_id"], kind="stable").reset_index(drop=True)
        df["dispute_id"] = [f"DSP{i:05d}" for i in range(1, len(df) + 1)]
        disputes = df.assign(
            dispute_status=DisputeStatus.RECEIVED, assigned_staff_id=None, resolved_at=None, resolution_summary=None
        )[DISPUTE_COLUMNS]
        history = pd.DataFrame(
            {
                "history_id": [f"H{i:07d}" for i in range(1, len(df) + 1)],
                "entity_type": EntityType.DISPUTE,
                "entity_id": df["dispute_id"],
                "from_status": None,
                "to_status": DisputeStatus.RECEIVED,
                "changed_by": SYSTEM_STAFF_ID,
                "changed_at": df["received_at"],
                "note": [f"고객 이의제기 접수 ({c})" for c in df["channel"]],
            }
        )[HISTORY_COLUMNS]
        labels = self.labels.reset_index()
        labels["has_dispute"] = labels["invoice_id"].isin(df["invoice_id"])
        return DisputeResult(
            disputes=disputes,
            status_history=history,
            gt_invoice_labels=labels,
            gt_dispute_expectations=df[EXPECTATION_COLUMNS].reset_index(drop=True),
        )


def generate_disputes(
    config: GenerationConfig, billing: InjectionResult, payments: PaymentResult, holidays: dict[date, str]
) -> DisputeResult:
    """앞 단계 결과를 읽기만 하고 이의제기·접수 이력·정답을 새로 만든다."""
    maker = _DisputeMaker(config, billing, payments, holidays)
    maker.make()
    return maker.result()
