"""채점 입력 읽기: 정답 파일(gt_invoice_labels.csv)과 DB의 탐지 결과·청구서 청구액."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import psycopg

LABEL_FILE = "gt_invoice_labels.csv"
DISPUTE_EXPECTATION_FILE = "gt_dispute_expectations.csv"
DIAGNOSIS_FILE = "dispute_diagnosis.csv"  # scripts/process_disputes.py가 만든 진단 결과 (정답 정보 없음)
DETECTION_COLUMNS = ["detection_id", "rule_code", "invoice_id", "line_id", "severity", "impact_amount",
                     "review_status", "related_errors", "assessment"]


class EvaluationInputError(RuntimeError):
    """채점할 수 없는 입력 (실행 결과 없음, 정답 없음, 정답과 데이터가 다름)."""


def load_labels(ground_truth_dir: Path) -> pd.DataFrame:
    """정답 라벨을 타입에 맞게 읽는다. 인덱스 = invoice_id."""
    path = Path(ground_truth_dir) / LABEL_FILE
    if not path.exists():
        raise EvaluationInputError(f"정답 파일이 없습니다: {path}")
    raw = pd.read_csv(path, dtype=str, keep_default_na=False)
    out = pd.DataFrame({
        "invoice_id": raw["invoice_id"],
        "scenario_code": raw["scenario_code"],
        "expected_rule": raw["expected_rule"],
        "is_billing_error": raw["is_billing_error"] == "True",
        "is_payment_error": raw["is_payment_error"] == "True",
        "billed_total_amount": raw["billed_total_amount"].astype(int),
        "billing_error_amount": raw["billing_error_amount"].astype(int),
        "payment_error_amount": raw["payment_error_amount"].astype(int),
    })
    if out["invoice_id"].duplicated().any():
        raise EvaluationInputError("정답 파일에 invoice_id가 중복되어 있습니다")
    return out.set_index("invoice_id")


def latest_run_id(conn: psycopg.Connection) -> str:
    row = conn.execute("SELECT max(run_id) FROM detection_results").fetchone()
    if row[0] is None:
        raise EvaluationInputError("탐지 결과가 없습니다. 먼저 scripts/run_detection.py를 실행하세요.")
    return row[0]


def read_detections(conn: psycopg.Connection, run_id: str) -> pd.DataFrame:
    cur = conn.execute(
        """SELECT detection_id, rule_code, invoice_id, line_id, severity, impact_amount, review_status,
                  evidence -> 'related_errors', evidence ->> 'assessment'
           FROM detection_results WHERE run_id = %s ORDER BY detection_id""", (run_id,))
    df = pd.DataFrame(cur.fetchall(), columns=DETECTION_COLUMNS)
    if df.empty:
        raise EvaluationInputError(f"실행 번호 {run_id}의 탐지 결과가 없습니다")
    df["impact_amount"] = df["impact_amount"].astype(int)
    df["related_errors"] = [list(v) if v else [] for v in df["related_errors"]]
    return df


def read_invoice_totals(conn: psycopg.Connection) -> dict[str, int]:
    return {r[0]: int(r[1]) for r in conn.execute("SELECT invoice_id, total_amount FROM invoices")}


def check_consistency(labels: pd.DataFrame, invoice_totals: dict[str, int]) -> None:
    """정답이 지금 DB 데이터에서 만들어졌는지 확인한다 (결정 E5). 다르면 채점하지 않는다."""
    gt_ids, db_ids = set(labels.index), set(invoice_totals)
    if gt_ids != db_ids:
        raise EvaluationInputError(
            f"정답과 DB의 청구서 목록이 다릅니다 (정답에만 {len(gt_ids - db_ids)}건, DB에만 {len(db_ids - gt_ids)}건). "
            "데이터를 다시 만들었다면 DB에 다시 적재하고 탐지를 다시 실행하세요.")
    diff = [i for i in sorted(gt_ids) if int(labels.at[i, "billed_total_amount"]) != invoice_totals[i]]
    if diff:
        raise EvaluationInputError(f"정답과 DB의 청구액이 다른 청구서가 {len(diff)}건 있습니다 (예: {diff[0]})")


def load_dispute_expectations(ground_truth_dir: Path) -> pd.DataFrame:
    path = Path(ground_truth_dir) / DISPUTE_EXPECTATION_FILE
    if not path.exists():
        raise EvaluationInputError(f"정답 파일이 없습니다: {path}")
    raw = pd.read_csv(path, dtype=str, keep_default_na=False)
    return pd.DataFrame({
        "dispute_id": raw["dispute_id"], "invoice_id": raw["invoice_id"],
        "expected_conclusion": raw["expected_conclusion"], "expected_reason_code": raw["expected_reason_code"],
        "expected_correction_amount": raw["expected_correction_amount"].astype(int),
        "expected_refund_amount": raw["expected_refund_amount"].astype(int),
    }).set_index("dispute_id")


def load_dispute_diagnosis(reports_dir: Path) -> pd.DataFrame | None:
    """저장된 이의제기 진단 결과. 아직 없으면 None (이의제기 지표는 '측정 안 함')."""
    path = Path(reports_dir) / DIAGNOSIS_FILE
    if not path.exists():
        return None
    raw = pd.read_csv(path, dtype=str, keep_default_na=False)
    raw["correction_amount"] = raw["correction_amount"].astype(int)
    raw["refund_amount"] = raw["refund_amount"].astype(int)
    return raw.set_index("dispute_id")


def read_dispute_statuses(conn: psycopg.Connection) -> dict[str, tuple[str, str]]:
    """이의제기 → (청구서, 현재 상태)."""
    return {r[0]: (r[1], r[2]) for r in conn.execute("SELECT dispute_id, invoice_id, dispute_status FROM disputes")}


def read_corrections(conn: psycopg.Connection) -> pd.DataFrame:
    cur = conn.execute("""SELECT correction_id, invoice_id, dispute_id, correction_status, correction_amount
                          FROM corrections ORDER BY correction_id""")
    df = pd.DataFrame(cur.fetchall(), columns=[c.name for c in cur.description])
    df["correction_amount"] = df["correction_amount"].astype("int64")
    return df
