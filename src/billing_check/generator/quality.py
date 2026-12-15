"""생성 데이터 품질 검사 T14·T15·T17·T18·T23 — 정답(Ground Truth)이 필요한 검사 (S4 결정 V1).

정답을 읽기 때문에 생성기 패키지 안에 둔다(정답 접근 허용 범위: 생성기·평가 모듈).
업무 코드용 무결성 검사(validation/)와 분리해, 앞서 승인한 정답 접근 제한 원칙을 지킨다.
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

from billing_check.billing.calculator import reprice_from_source
from billing_check.billing.rates import BillingPeriod, Rate
from billing_check.codes import USAGE_ITEMS, PaymentStatus, PlanId, ScenarioCode
from billing_check.config import GenerationConfig
from billing_check.fingerprint import canonical_csv
from billing_check.generator.changes import apply_changes, as_text_frame, revert_changes
from billing_check.validation.integrity import CheckResult
from billing_check.validation.loading import VIOLATION_COLUMNS, LoadedData

TRACKED_TABLES = [("usage_records", "usage_id"), ("invoices", "invoice_id"), ("invoice_lines", "line_id"), ("payments", "payment_id")]


@dataclass
class GroundTruthData:
    labels: pd.DataFrame  # gt_invoice_labels (필요한 금액 칸은 정수로)
    injections: pd.DataFrame  # gt_injections (문자열 그대로)
    baseline: dict[str, pd.DataFrame]  # 주입 전 기준 표 (문자열 그대로)


def _text(raw: bytes) -> pd.DataFrame:
    return pd.read_csv(io.BytesIO(raw), dtype=str, keep_default_na=False)


def _typed_labels(text: pd.DataFrame) -> pd.DataFrame:
    labels = text.copy()
    for col in ("correct_total_amount", "billed_total_amount", "billing_error_amount"):
        labels[col] = labels[col].astype(int)
    return labels


def load_ground_truth(folder: Path) -> GroundTruthData:
    folder = Path(folder)
    return GroundTruthData(
        labels=_typed_labels(_text((folder / "gt_invoice_labels.csv").read_bytes())),
        injections=_text((folder / "gt_injections.csv").read_bytes()),
        baseline={name: _text((folder / "baseline" / f"{name}.csv").read_bytes()) for name, _ in TRACKED_TABLES},
    )


def ground_truth_from_frames(labels: pd.DataFrame, injections: pd.DataFrame, baseline: dict[str, pd.DataFrame]) -> GroundTruthData:
    """메모리의 표를 파일과 같은 형식으로 바꿔 쓴다."""
    return GroundTruthData(
        labels=_typed_labels(_text(canonical_csv(labels))),
        injections=_text(canonical_csv(injections)),
        baseline={name: _text(canonical_csv(df)) for name, df in baseline.items()},
    )


def _v(code, table, row_id, column, value, message) -> dict:
    return {"check": code, "table": table, "row_id": str(row_id), "column": column, "value": str(value), "message": message}


def _recalculated_totals(app: dict[str, pd.DataFrame]) -> dict[str, int]:
    """원천 데이터(최종 사용량 ②·계약·요율)로 모든 청구서를 다시 계산한 최종 청구액."""
    rates = [Rate.from_record(r) for r in app["plan_rates"].to_dict("records")]
    contracts = app["contracts"].set_index("contract_id")
    usage = app["usage_records"].set_index(["contract_id", "usage_period_start", "usage_type"])["quantity"]
    totals = {}
    for r in app["invoices"].itertuples():
        c = contracts.loc[r.contract_id]
        qty = {item: int(usage[(r.contract_id, r.billing_period_start, str(item))]) for item in USAGE_ITEMS}
        priced = reprice_from_source(PlanId(c["plan_id"]), int(c["discount_pct"]), qty, rates,
                                     BillingPeriod.of_month(f"{r.billing_period_start:%Y-%m}"))
        totals[r.invoice_id] = priced.amount.total_amount
    return totals


def run_quality_checks(app: LoadedData, gt: GroundTruthData, config: GenerationConfig) -> list[CheckResult]:
    t = app.tables
    labels = gt.labels.set_index("invoice_id")
    invoices = t["invoices"].set_index("invoice_id")
    recalculated = _recalculated_totals(t)

    t14, t15 = [], []
    for iid, total in recalculated.items():
        scenario = labels.at[iid, "scenario_code"] if iid in labels.index else None
        if scenario in (ScenarioCode.NORMAL, ScenarioCode.GENUINE_SPIKE) and int(invoices.at[iid, "total_amount"]) != total:
            t14.append(_v("T14", "invoices", iid, "total_amount", invoices.at[iid, "total_amount"],
                          f"정상 청구서인데 원천 재계산값({total:,})과 다릅니다"))
        if iid not in labels.index or int(labels.at[iid, "correct_total_amount"]) != total:
            got = labels.at[iid, "correct_total_amount"] if iid in labels.index else "없음"
            t15.append(_v("T15", "gt_invoice_labels", iid, "correct_total_amount", got,
                          f"정답 정상 금액이 원천 재계산값({total:,})과 다릅니다"))

    t17 = []
    pay = t["payments"]
    paid = pay[pay["payment_status"] == PaymentStatus.SUCCESS].groupby("invoice_id")["payment_amount"].sum()
    for iid, row in labels.iterrows():
        if row["scenario_code"] != ScenarioCode.NORMAL or iid not in invoices.index:
            continue
        if invoices.at[iid, "due_date"] < config.as_of_date and int(paid.get(iid, 0)) != int(invoices.at[iid, "total_amount"]):
            t17.append(_v("T17", "payments", iid, "payment_amount", int(paid.get(iid, 0)),
                          f"정상 청구서(기한 경과)인데 성공 결제 합계가 청구액({int(invoices.at[iid, 'total_amount']):,})과 다릅니다"))

    t18 = []
    counts = gt.labels["scenario_code"].value_counts().to_dict()
    for scenario, n in config.scenario_counts.items():
        if counts.get(str(scenario), 0) != n:
            t18.append(_v("T18", "gt_invoice_labels", scenario, "scenario_code", counts.get(str(scenario), 0), f"주입 건수가 설정값 {n}과 다릅니다"))
    if not gt.labels["invoice_id"].is_unique or set(gt.labels["invoice_id"]) != set(invoices.index):
        t18.append(_v("T18", "gt_invoice_labels", "-", "invoice_id", "", "정답 라벨이 청구서마다 정확히 1행이 아닙니다"))
    per_injection = gt.injections.groupby("injection_id").agg(invoices=("invoice_id", "nunique"), scenarios=("scenario_code", "nunique"))
    for inj, r in per_injection[(per_injection["invoices"] != 1) | (per_injection["scenarios"] != 1)].iterrows():
        t18.append(_v("T18", "gt_injections", inj, "invoice_id", "", "주입 1건이 청구서 1건·시나리오 1개가 아닙니다"))
    first = gt.injections.drop_duplicates("invoice_id").set_index("invoice_id")["scenario_code"]
    for iid, scenario in first.items():
        if iid not in labels.index or labels.at[iid, "scenario_code"] != scenario:
            t18.append(_v("T18", "gt_injections", iid, "scenario_code", scenario, "주입 기록과 정답 라벨의 시나리오가 다릅니다"))

    t23 = []
    for table, key in TRACKED_TABLES:
        final_text = as_text_frame(t[table])
        if not apply_changes(gt.baseline[table], key, table, gt.injections).equals(final_text):
            t23.append(_v("T23", table, "-", "", "", "기준 + 주입 기록 ≠ 최종 (기록되지 않은 변경 또는 기록 오류)"))
        if not revert_changes(final_text, key, table, gt.injections).equals(as_text_frame(gt.baseline[table])):
            t23.append(_v("T23", table, "-", "", "", "최종 − 주입 기록 ≠ 기준 (복원 실패)"))

    def result(code, title, rows):
        return CheckResult(code, title, pd.DataFrame(rows, columns=VIOLATION_COLUMNS))

    return [
        result("T14", "정상 청구서 = 원천 재계산 (정답 사용)", t14),
        result("T15", "정답 정상 금액 = 원천 재계산 (정답 사용)", t15),
        result("T17", "정상 청구서 기한 경과분 완납 (정답 사용)", t17),
        result("T18", "주입 건수·청구서당 시나리오 1개 (정답 사용)", t18),
        result("T23", "기준 + 주입 기록 = 최종, 복원 가능 (정답 사용)", t23),
    ]

