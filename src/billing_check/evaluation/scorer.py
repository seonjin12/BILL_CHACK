"""채점 지표 계산 (설계서 6.5). 표(탐지 결과·정답 라벨)만 받는 순수 함수다.

- 채점 단위는 **청구서**다. 한 청구서에 같은 규칙이 여러 줄 걸려도 1건으로 센다.
- 규칙별 "찾아야 할 청구서" = 정답의 expected_rule이 그 규칙인 청구서.
- 비율은 정수 분자·분모로 계산한다 (부동소수점 비교 없음).
- R07은 정밀도를 재지 않는다. 청구 오류 청구서에 붙은 R07은 '오류 동반' 표시가 맞는지만 본다 (설계서 4.3).
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pandas as pd

BILLING_RULES = ("R01", "R02", "R03", "R04")
COLLECTION_RULES = ("R05", "R06")
SCORED_RULES = BILLING_RULES + COLLECTION_RULES
NORMAL, GENUINE_SPIKE = "NORMAL", "GENUINE_SPIKE"


@dataclass(frozen=True)
class Ratio:
    num: int
    den: int

    @property
    def defined(self) -> bool:
        return self.den > 0

    def text(self) -> str:
        if not self.defined:
            return "해당 없음 (0건)"
        return f"{self.num}/{self.den} ({self.num * 1000 // self.den / 10:.1f}%)"


@dataclass
class Metric:
    key: str
    name: str
    ratio: Ratio
    target: str  # "100%" 또는 "0%"
    cases: list[str] = field(default_factory=list)  # 목표를 깨뜨린 청구서

    @property
    def passed(self) -> bool:
        if not self.ratio.defined:
            return True
        return self.ratio.num == (self.ratio.den if self.target == "100%" else 0)


@dataclass
class RuleScore:
    rule: str
    injected: int
    detected: int
    recall: Ratio
    precision: Ratio
    amount: Ratio
    misses: list[str]
    false_positives: list[str]
    amount_mismatches: list[str]

    @property
    def passed(self) -> bool:
        return not (self.misses or self.false_positives or self.amount_mismatches)


@dataclass
class Evaluation:
    rules: list[RuleScore]
    metrics: list[Metric]
    detection_rows: int
    review_status_counts: dict[str, int]
    dispute_metrics: list[Metric] = field(default_factory=list)  # 비어 있으면 '측정 안 함'
    correction_metrics: list[Metric] = field(default_factory=list)  # 비어 있으면 '측정 안 함' (정정이 아직 없음)

    @property
    def passed(self) -> bool:
        return (all(r.passed for r in self.rules) and all(m.passed for m in self.metrics)
                and all(m.passed for m in self.dispute_metrics) and all(m.passed for m in self.correction_metrics))


def _invoices(detections: pd.DataFrame, rules) -> set[str]:
    return set(detections.loc[detections["rule_code"].isin(rules), "invoice_id"])


def _amount_mismatches(detections: pd.DataFrame, labels: pd.DataFrame, rules, column: str) -> tuple[set[str], list[str]]:
    rows = detections[detections["rule_code"].isin(rules)]
    invoices = set(rows["invoice_id"])
    bad = sorted({r.invoice_id for r in rows.itertuples() if r.impact_amount != int(labels.at[r.invoice_id, column])})
    return invoices, bad


def score(detections: pd.DataFrame, labels: pd.DataFrame) -> Evaluation:
    """detections: rule_code, invoice_id, severity, impact_amount, related_errors(목록) 컬럼.
    labels: 인덱스 invoice_id, scenario_code, expected_rule, is_billing_error, billing_error_amount, payment_error_amount."""
    unknown = set(detections["invoice_id"]) - set(labels.index)
    if unknown:
        raise ValueError(f"정답에 없는 청구서의 탐지 결과가 있습니다: {sorted(unknown)[:3]}")

    rules = []
    for rule in SCORED_RULES:
        column = "billing_error_amount" if rule in BILLING_RULES else "payment_error_amount"
        truth = set(labels.index[labels["expected_rule"] == rule])
        found, bad_amount = _amount_mismatches(detections, labels, [rule], column)
        hits = truth & found
        rules.append(RuleScore(
            rule=rule, injected=len(truth), detected=len(found),
            recall=Ratio(len(hits), len(truth)), precision=Ratio(len(hits), len(found)),
            amount=Ratio(len(found) - len(bad_amount), len(found)),
            misses=sorted(truth - found), false_positives=sorted(found - truth), amount_mismatches=bad_amount,
        ))

    scenario = labels["scenario_code"]
    normal = set(labels.index[scenario == NORMAL])
    spikes = set(labels.index[scenario == GENUINE_SPIKE])
    billing_errors = set(labels.index[labels["is_billing_error"]])
    errors = set(detections.loc[detections["severity"] == "ERROR", "invoice_id"])
    r07 = detections[detections["rule_code"] == "R07"]
    r07_invoices = set(r07["invoice_id"])
    genuine = {r.invoice_id for r in r07.itertuples() if not r.related_errors}
    accompanied_ok = {r.invoice_id for r in r07.itertuples() if r.related_errors}

    billing_found, billing_bad = _amount_mismatches(detections, labels, BILLING_RULES, "billing_error_amount")
    payment_found, payment_bad = _amount_mismatches(detections, labels, COLLECTION_RULES, "payment_error_amount")
    r07_on_errors = r07_invoices & billing_errors
    unexpected_r07 = r07_invoices - normal - spikes - billing_errors

    metrics = [
        Metric("normal_false_positive", "정상 청구서 오탐률 (ERROR가 붙은 정상 청구서)",
               Ratio(len(normal & errors), len(normal)), "0%", sorted(normal & errors)),
        Metric("billing_amount", "청구 금액 정확도 (R01~R04 탐지 청구서, 금액 영향 = 정답 청구 오류 금액)",
               Ratio(len(billing_found) - len(billing_bad), len(billing_found)), "100%", billing_bad),
        Metric("payment_amount", "수납 금액 정확도 (R05·R06 탐지 청구서, 금액 영향 = 정답 수납 차액)",
               Ratio(len(payment_found) - len(payment_bad), len(payment_found)), "100%", payment_bad),
        Metric("r07_recall", "R07 경고 재현율 (실사용 급증 청구서에 경고 + '실사용 증가 추정')",
               Ratio(len(spikes & genuine), len(spikes)), "100%", sorted(spikes - genuine)),
        Metric("r07_normal_rate", "R07 정상 청구서 경고율",
               Ratio(len(normal & r07_invoices), len(normal)), "0%", sorted(normal & r07_invoices)),
        Metric("r07_accompanied", "R07 오류 동반 표시 (청구 오류 청구서에 붙은 경고가 '오류 동반'인 비율)",
               Ratio(len(r07_on_errors & accompanied_ok), len(r07_on_errors)), "100%",
               sorted(r07_on_errors - accompanied_ok)),
        Metric("spike_with_error", "실사용 급증 청구서에 붙은 ERROR (청구가 정상이므로 0이어야 함)",
               Ratio(len(spikes & errors), len(spikes)), "0%", sorted(spikes & errors)),
        Metric("unexpected_r07", "예상 밖 R07 (정상·실사용 급증·청구 오류 어디에도 해당하지 않는 청구서의 경고)",
               Ratio(len(unexpected_r07), len(r07_invoices)), "0%", sorted(unexpected_r07)),
    ]
    status = detections["review_status"].value_counts().to_dict() if "review_status" in detections else {}
    return Evaluation(rules, metrics, len(detections), {k: int(v) for k, v in status.items()})


CORRECTION_REQUIRED = "CORRECTION_REQUIRED"
EXPECTED_STATUS = {True: {"IN_REVIEW", "RESOLVED_CORRECTED"}, False: {"RESOLVED_NO_ERROR"}}
"""정정 처리 전: 정정이 필요한 건은 검토 중 또는 정정 후 종결, 그 밖은 정상 안내 후 종결.
정정 처리 후(require_corrected=True): 정정이 필요한 건은 정정 후 종결(RESOLVED_CORRECTED)만 통과."""


def score_disputes(diagnosis: pd.DataFrame, expectations: pd.DataFrame,
                   statuses: dict[str, tuple[str, str]], *, require_corrected: bool = False) -> list[Metric]:
    """이의제기 결론 일치 (설계서 6.5) + 처리 상태.

    diagnosis: 인덱스 dispute_id, invoice_id, conclusion, reason_code, correction_amount, refund_amount.
    expectations: 인덱스 dispute_id, invoice_id, expected_* (정답).
    결론·사유·정정 금액·환불 금액이 모두 같아야 1건 일치로 센다."""
    mismatched, wrong_status = [], []
    for did, e in expectations.iterrows():
        if did not in diagnosis.index:
            mismatched.append(did)
        else:
            d = diagnosis.loc[did]
            same = (d["invoice_id"] == e["invoice_id"] and d["conclusion"] == e["expected_conclusion"]
                    and d["reason_code"] == e["expected_reason_code"]
                    and int(d["correction_amount"]) == int(e["expected_correction_amount"])
                    and int(d["refund_amount"]) == int(e["expected_refund_amount"]))
            if not same:
                mismatched.append(did)
        status = statuses.get(did, ("", ""))[1]
        needs = e["expected_conclusion"] == CORRECTION_REQUIRED
        allowed = {"RESOLVED_CORRECTED"} if needs and require_corrected else EXPECTED_STATUS[needs]
        if status not in allowed:
            wrong_status.append(did)
    n = len(expectations)
    return [
        Metric("dispute_conclusion", "이의제기 결론 일치 (결론·사유·정정 금액·환불 금액)",
               Ratio(n - len(mismatched), n), "100%", sorted(mismatched)),
        Metric("dispute_status", "이의제기 처리 상태 (정상 → 정상 종결, 정정 필요 → " + ("정정 후 종결)" if require_corrected else "검토 중 또는 정정 후 종결)"),
               Ratio(n - len(wrong_status), n), "100%", sorted(wrong_status)),
    ]


def score_corrections(corrections: pd.DataFrame, labels: pd.DataFrame) -> list[Metric]:
    """정정 금액 일치 (S10 결정 G11).

    corrections: invoice_id, correction_status, correction_amount (DB corrections).
    청구 오류 청구서마다 승인된 정정 금액의 합 = 정답 정상 금액 − 청구액(= −billing_error_amount)이어야 한다.
    청구 오류가 없는 청구서에 승인된 정정이 있으면 '예상 밖 정정'."""
    approved = corrections[corrections["correction_status"] == "APPROVED"]
    net = approved.groupby("invoice_id")["correction_amount"].sum().to_dict()
    errors = labels[labels["is_billing_error"]]
    wrong = sorted(iid for iid, row in errors.iterrows() if net.get(iid, 0) != -int(row["billing_error_amount"]))
    others = labels[~labels["is_billing_error"]]
    unexpected = sorted(iid for iid in net if iid not in errors.index and net[iid] != 0)
    return [
        Metric("correction_amount", "정정 금액 일치 (청구 오류 청구서, 승인된 정정 합 = 정상 금액 − 청구액)",
               Ratio(len(errors) - len(wrong), len(errors)), "100%", wrong),
        Metric("unexpected_correction", "예상 밖 정정 (청구 오류가 없는 청구서의 승인된 정정)",
               Ratio(len(unexpected), len(others)), "0%", unexpected),
    ]
