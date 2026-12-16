"""S3-e 결제 생성 + 미결제(R05)·결제 불일치(R06) — 설계서 STEP 2 ⑨, 3.7, 4.6, 4.7, 12.2.

1단계 기준 결제(baseline): "문제가 없었다면 일어났을 결제". 고객은 받은 청구서 금액(오류 포함) 그대로 낸다.
2단계 수납 시나리오: 기준 결제의 복사본에만, 변경 기록 장치를 거쳐 넣는다.
  - UNPAID (R05) 16건: 자동이체 10건은 '실패' 기록만 남기고, 6건은 결제 기록 자체를 지운다
  - PAYMENT_MISMATCH (R06) 12건: 부분 납부 6건(청구액의 절반, 천 원 단위 버림), 이중 결제 6건(다음 날 다른 수단으로 한 번 더)
청구서·청구 상세는 읽기만 한다. 수납 문제는 청구 금액이 맞으므로 청구 데이터를 고치지 않는다(승인 조건 2).

정답 라벨에 결제 칸을 채운다: is_payment_error, expected_paid_amount(= 청구액), actual_paid_amount(기준일까지 성공 결제 합),
payment_error_amount(= 실제 − 기대, 단 납부기한 전이고 초과 납부가 아니면 0), expected_payment_state(시나리오로 정한 기대 수납 상태).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

import numpy as np
import pandas as pd

from billing_check.codes import (
    SCENARIO_EXPECTED_RULE,
    PaymentMethod,
    PaymentState,
    PaymentStatus,
    ScenarioCode,
)
from billing_check.config import GenerationConfig
from billing_check.generator.changes import ChangeRecorder
from billing_check.generator.injection import InjectionResult
from billing_check.generator.master import MasterData, random_day
from billing_check.generator.seeds import stage_rng

PAYMENT_COLUMNS = ["payment_id", "invoice_id", "payment_date", "payment_amount", "payment_method", "payment_status"]

METHOD_WEIGHTS = {  # 계약별 주 결제 수단 (설계서 STEP 2 ⑨)
    PaymentMethod.BANK_TRANSFER: 0.40,
    PaymentMethod.CARD: 0.25,
    PaymentMethod.AUTO_DEBIT: 0.35,
}
AUTO_DEBIT_FAIL_SHARE = 0.04  # 자동이체 실패 후 재시도 성공
AUTO_DEBIT_RETRY_DAYS = (3, 7)
LATE_SHARE = 0.05  # 기한 후 완납 (연체 후 완납, 오류 아님)
LATE_DAYS = (1, 20)
SPLIT_SHARE = 0.03  # 2회 분할 완납
PENDING_MONTH_PAID_SHARE = 0.92  # 기준일에 아직 기한 전인 달: 자동이체가 아닌 고객 중 미리 낸 비율
UNPAID_AUTO_DEBIT = 10  # 미결제 중 '자동이체 실패만 남은' 건수 (나머지는 결제 시도 없음)
PARTIAL_COUNT = 6  # 결제 불일치 중 부분 납부 (나머지는 이중 결제)
PARTIAL_RATIO = 0.5


@dataclass
class PaymentResult:
    baseline_payments: pd.DataFrame  # 기준 결제 (수납 시나리오 주입 전, 정답 폴더에 보존)
    payments: pd.DataFrame  # 최종 결제 (앱 데이터)
    gt_invoice_labels: pd.DataFrame  # 결제 칸·수납 시나리오가 채워진 정답 라벨
    gt_injections: pd.DataFrame  # 수납 시나리오 주입 기록 (S3-d 기록에 이어 번호)


# ---------------------------------------------------------------------------
# 1단계: 기준 결제
# ---------------------------------------------------------------------------


def _contract_methods(master: MasterData, rng: np.random.Generator) -> dict[str, PaymentMethod]:
    methods, weights = list(METHOD_WEIGHTS), list(METHOD_WEIGHTS.values())
    return {cid: PaymentMethod(methods[int(rng.choice(len(methods), p=weights))]) for cid in master.contracts["contract_id"]}


def _baseline_payments(
    config: GenerationConfig, invoices: pd.DataFrame, method_of: dict[str, PaymentMethod], rng: np.random.Generator
) -> tuple[pd.DataFrame, dict[str, PaymentState]]:
    """청구서마다 정상 결제를 만든다. 두 번째 값은 청구서별 기대 수납 상태(PAID 또는 PENDING)."""
    as_of = config.as_of_date
    rows, state = [], {}
    for inv in invoices.sort_values("invoice_id").itertuples(index=False):
        total, issued, due = int(inv.total_amount), inv.invoice_date, inv.due_date
        method = method_of[inv.contract_id]

        def pay(
            day: date, amount: int, status: PaymentStatus = PaymentStatus.SUCCESS,
            how: PaymentMethod = method, invoice_id: str = inv.invoice_id,
        ) -> None:
            rows.append({"invoice_id": invoice_id, "payment_date": day, "payment_amount": amount, "payment_method": how, "payment_status": status})

        if not due < as_of:  # 기준일에 아직 납부기한 전 (10월분)
            if method != PaymentMethod.AUTO_DEBIT and rng.random() < PENDING_MONTH_PAID_SHARE:
                pay(random_day(rng, issued, as_of), total)
                state[inv.invoice_id] = PaymentState.PAID
            else:
                state[inv.invoice_id] = PaymentState.PENDING  # 자동이체는 25일에 빠져나간다
            continue

        state[inv.invoice_id] = PaymentState.PAID
        if method == PaymentMethod.AUTO_DEBIT:
            if rng.random() < AUTO_DEBIT_FAIL_SHARE:
                pay(due, total, PaymentStatus.FAILED)
                pay(min(due + timedelta(days=int(rng.integers(*AUTO_DEBIT_RETRY_DAYS, endpoint=True))), as_of), total)
            else:
                pay(due, total)
            continue

        r = rng.random()
        if r < LATE_SHARE:
            pay(min(due + timedelta(days=int(rng.integers(*LATE_DAYS, endpoint=True))), as_of), total)
        elif r < LATE_SHARE + SPLIT_SHARE and total >= 2_000:
            first_day = random_day(rng, issued, due - timedelta(days=5))
            first = total // 2 // 1000 * 1000
            pay(first_day, first)
            pay(random_day(rng, first_day + timedelta(days=1), due), total - first)
        else:
            pay(random_day(rng, issued, due), total)

    df = pd.DataFrame(rows)
    df["_order"] = range(len(df))
    df = df.sort_values(["payment_date", "invoice_id", "_order"]).drop(columns="_order").reset_index(drop=True)
    df.insert(0, "payment_id", [f"PAY{i:07d}" for i in range(1, len(df) + 1)])
    return df[PAYMENT_COLUMNS], state


# ---------------------------------------------------------------------------
# 2단계: 수납 시나리오 주입
# ---------------------------------------------------------------------------


class _PaymentInjector:
    def __init__(self, config, invoices, labels, baseline, method_of, rng, first_injection_no, first_change_seq):
        self.config, self.rng, self.method_of = config, rng, method_of
        self.inv = invoices.set_index("invoice_id")
        self.labels = labels.copy().set_index("invoice_id", drop=False)
        self.rec = ChangeRecorder({"payments": (baseline, "payment_id")}, first_change_seq=first_change_seq)
        self.injection_no = first_injection_no - 1
        self.next_payment_no = len(baseline) + 1

    def begin(self, scenario: ScenarioCode, invoice_id: str, note: str) -> None:
        self.injection_no += 1
        self.rec.begin(f"INJ{self.injection_no:03d}", scenario, invoice_id, note)

    def payments_of(self, invoice_id: str) -> pd.DataFrame:
        p = self.rec.rows("payments")
        return p[p["invoice_id"] == invoice_id]

    def candidates(self, predicate) -> list[str]:
        ids = [i for i in self.labels.index if self.labels.at[i, "scenario_code"] == ScenarioCode.NORMAL and predicate(i)]
        return [ids[k] for k in self.rng.permutation(len(ids))]

    def overdue(self, invoice_id: str) -> bool:
        return self.inv.at[invoice_id, "due_date"] < self.config.as_of_date

    def single_success(self, invoice_id: str) -> bool:
        p = self.payments_of(invoice_id)
        return len(p) == 1 and p["payment_status"].iloc[0] == PaymentStatus.SUCCESS

    def label(self, invoice_id: str, scenario: ScenarioCode) -> None:
        self.labels.loc[invoice_id, ["scenario_code", "expected_rule"]] = [scenario, SCENARIO_EXPECTED_RULE[scenario]]

    def inject_unpaid(self, n: int, n_auto_debit: int) -> dict[str, PaymentState]:
        states = {}
        auto = self.candidates(lambda i: self.overdue(i) and self.method_of[self.inv.at[i, "contract_id"]] == PaymentMethod.AUTO_DEBIT)
        other = self.candidates(lambda i: self.overdue(i) and self.method_of[self.inv.at[i, "contract_id"]] != PaymentMethod.AUTO_DEBIT)
        if len(auto) < n_auto_debit or len(other) < n - n_auto_debit:
            raise RuntimeError("미결제 대상이 부족합니다")
        for iid in auto[:n_auto_debit]:
            p = self.payments_of(iid)
            self.begin(ScenarioCode.UNPAID, iid, "자동이체 잔액 부족으로 결제 실패, 재시도 없음 → 미납")
            failed = p[p["payment_status"] == PaymentStatus.FAILED]
            for pid in p.index[p["payment_status"] == PaymentStatus.SUCCESS]:
                if failed.empty:
                    self.rec.set("payments", pid, "payment_status", PaymentStatus.FAILED)  # 성공 → 실패
                else:
                    self.rec.delete("payments", pid)  # 실패 후 재시도 성공 → 재시도 기록 삭제
            self.label(iid, ScenarioCode.UNPAID)
            states[iid] = PaymentState.UNPAID
        for iid in other[: n - n_auto_debit]:
            self.begin(ScenarioCode.UNPAID, iid, f"{self.method_of[self.inv.at[iid, 'contract_id']]} 고객이 납부하지 않음(결제 시도 없음) → 미납")
            for pid in list(self.payments_of(iid).index):
                self.rec.delete("payments", pid)
            self.label(iid, ScenarioCode.UNPAID)
            states[iid] = PaymentState.UNPAID
        return states

    def inject_mismatch(self, n: int, n_partial: int) -> dict[str, PaymentState]:
        states = {}
        partial = self.candidates(
            lambda i: self.overdue(i) and self.single_success(i)
            and self.method_of[self.inv.at[i, "contract_id"]] != PaymentMethod.AUTO_DEBIT
        )
        for iid in partial[:n_partial]:
            total = int(self.inv.at[iid, "total_amount"])
            amount = int(total * PARTIAL_RATIO) // 1000 * 1000
            pid = self.payments_of(iid).index[0]
            self.begin(ScenarioCode.PAYMENT_MISMATCH, iid, f"부분 납부: 청구 {total:,}원 중 {amount:,}원만 송금(천 원 단위)")
            self.rec.set("payments", pid, "payment_amount", amount)
            self.label(iid, ScenarioCode.PAYMENT_MISMATCH)
            states[iid] = PaymentState.SHORT

        doubled = self.candidates(lambda i: self.single_success(i) and i not in states)
        picked = 0
        for iid in doubled:
            if picked == n - n_partial:
                break
            first = self.payments_of(iid).iloc[0]
            day = first["payment_date"] + timedelta(days=1)
            if day > self.config.as_of_date:
                continue
            method = PaymentMethod.BANK_TRANSFER if first["payment_method"] == PaymentMethod.CARD else PaymentMethod.CARD
            new_id = f"PAY{self.next_payment_no:07d}"
            self.next_payment_no += 1
            self.begin(ScenarioCode.PAYMENT_MISMATCH, iid, f"이중 결제: {first['payment_method']} 결제 다음 날 {method}로 같은 금액 {int(first['payment_amount']):,}원 한 번 더")
            self.rec.insert("payments", {"payment_id": new_id, "invoice_id": iid, "payment_date": day,
                                         "payment_amount": int(first["payment_amount"]), "payment_method": method,
                                         "payment_status": PaymentStatus.SUCCESS})
            self.label(iid, ScenarioCode.PAYMENT_MISMATCH)
            states[iid] = PaymentState.OVER
            picked += 1
        if len(states) < n:
            raise RuntimeError("결제 불일치 대상이 부족합니다")
        return states


def generate_payments(config: GenerationConfig, master: MasterData, billing: InjectionResult) -> PaymentResult:
    """S3-d 최종 청구서(청구 오류 포함)에 대한 결제를 만들고 수납 시나리오를 넣는다. 입력은 읽기만 한다."""
    rng = stage_rng(config.master_seed, "payments")
    method_of = _contract_methods(master, rng)
    baseline, expected_state = _baseline_payments(config, billing.invoices, method_of, rng)

    log = billing.gt_injections
    first_injection_no = log["injection_id"].str[3:].astype(int).max() + 1 if len(log) else 1
    inj = _PaymentInjector(config, billing.invoices, billing.gt_invoice_labels, baseline, method_of, rng,
                           first_injection_no=first_injection_no, first_change_seq=len(log) + 1)
    counts = config.scenario_counts
    expected_state.update(inj.inject_unpaid(counts[ScenarioCode.UNPAID], UNPAID_AUTO_DEBIT))
    expected_state.update(inj.inject_mismatch(counts[ScenarioCode.PAYMENT_MISMATCH], PARTIAL_COUNT))

    payments = inj.rec.frame("payments")
    labels = _fill_payment_labels(config, billing.invoices, inj.labels.reset_index(drop=True), payments, expected_state)
    return PaymentResult(baseline_payments=baseline, payments=payments, gt_invoice_labels=labels, gt_injections=inj.rec.change_log())


def _fill_payment_labels(config, invoices, labels, payments, expected_state) -> pd.DataFrame:
    paid = (
        payments[payments["payment_status"] == PaymentStatus.SUCCESS].groupby("invoice_id")["payment_amount"].sum()
    )
    inv = invoices.set_index("invoice_id")
    out = labels.copy()
    out["expected_paid_amount"] = out["invoice_id"].map(inv["total_amount"]).astype(int)
    out["actual_paid_amount"] = out["invoice_id"].map(paid).fillna(0).astype(int)
    overdue = out["invoice_id"].map(inv["due_date"]) < config.as_of_date
    diff = out["actual_paid_amount"] - out["expected_paid_amount"]
    out["payment_error_amount"] = diff.where(overdue | (diff > 0), 0).astype(int)
    out["expected_payment_state"] = out["invoice_id"].map(expected_state)
    out["is_payment_error"] = out["expected_payment_state"].isin([PaymentState.UNPAID, PaymentState.SHORT, PaymentState.OVER])
    return out
