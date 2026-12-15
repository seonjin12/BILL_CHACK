"""S3-g 파일 저장 — 앱 데이터와 정답 데이터를 폴더째 분리해 저장한다 (설계서 5.1 8단계, 5.7, 12.3).

저장 형식(G3): 데이터 지문을 계산할 때와 같은 CSV(UTF-8·BOM 없음·LF). 그래서 저장된 파일의 SHA-256이
곧 승인된 표 지문이 되고, "파일 = 승인된 데이터"를 해시 비교만으로 증명할 수 있다.

안전한 저장(G7): 임시 폴더(output.staging)에 먼저 쓴다 → 다시 읽어 검증한다 → 통과하면 output을 교체한다.
output이 이미 있으면 force 없이는 아무것도 바꾸지 않는다. 검증에 실패하면 output은 그대로 남는다.

재현성(G1): generation_meta.json에는 실행 일시를 넣지 않는다. 실행 일시는 generation_run.json에만 남기고,
이 파일만 재현성 비교에서 뺀다.
"""

from __future__ import annotations

import io
import json
import platform
import shutil
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from billing_check.codes import ScenarioCode
from billing_check.config import GENERATION_CONFIG_PATH, HOLIDAYS_CONFIG_PATH, OUTPUT_DIR, PROJECT_ROOT
from billing_check.fingerprint import canonical_csv, file_sha256, frame_fingerprint
from billing_check.generator.changes import apply_changes, as_text_frame, revert_changes
from billing_check.generator.payments import _contract_methods
from billing_check.generator.pipeline import GeneratedData
from billing_check.generator.quality import ground_truth_from_frames, run_quality_checks
from billing_check.generator.seeds import STAGE_IDS, stage_rng
from billing_check.validation.integrity import IntegrityContext, run_integrity_checks
from billing_check.validation.loading import load_app_frames

KST = timezone(timedelta(hours=9), "KST")
APPROVED_FINGERPRINTS_PATH = PROJECT_ROOT / "tests" / "fixtures" / "approved_fingerprints.json"
GENERATOR_VERSION = "0.1.0"
RUN_FILE = "generation_run.json"
META_FILE = "ground_truth/generation_meta.json"

# 설계서 STEP 1 ⑪·⑫ — 아직 비어 있는 표의 컬럼 (S7·S10에서 앱이 채운다)
DETECTION_COLUMNS = [
    "detection_id", "run_id", "rule_code", "invoice_id", "line_id", "finding_type", "severity",
    "expected_value", "actual_value", "impact_amount", "evidence", "detected_at", "review_status",
]
CORRECTION_COLUMNS = [
    "correction_id", "invoice_id", "dispute_id", "detection_id", "before_supply_amount", "before_vat_amount",
    "before_total_amount", "after_supply_amount", "after_vat_amount", "after_total_amount", "correction_amount",
    "reason_code", "reason_detail", "settlement_method", "correction_status", "requested_by", "requested_at",
    "approved_by", "processed_at",
]

# 앱 데이터에 있으면 안 되는 정답 컬럼 (정답 분리, 승인 조건 4)
GROUND_TRUTH_COLUMNS = {
    "scenario_code", "expected_rule", "is_billing_error", "is_payment_error", "correct_supply_amount",
    "correct_vat_amount", "correct_total_amount", "billed_total_amount", "billing_error_amount",
    "expected_paid_amount", "actual_paid_amount", "payment_error_amount", "has_dispute", "calculation_basis",
    "expected_payment_state", "expected_conclusion", "expected_reason_code", "expected_correction_amount",
    "expected_refund_amount", "expected_explanation", "injection_id", "original_value", "injected_value",
}

# T23 재구성·복원 대상: (표 이름, 키, 기준 파일, 최종 파일)
CHANGE_TRACKED = [
    ("usage_records", "usage_id", "ground_truth/baseline/usage_records.csv", "app_data/usage_records.csv"),
    ("invoices", "invoice_id", "ground_truth/baseline/invoices.csv", "app_data/invoices.csv"),
    ("invoice_lines", "line_id", "ground_truth/baseline/invoice_lines.csv", "app_data/invoice_lines.csv"),
    ("payments", "payment_id", "ground_truth/baseline/payments.csv", "app_data/payments.csv"),
]


class OutputExistsError(FileExistsError):
    """output 폴더가 이미 있는데 force 없이 저장하려 할 때."""


class OutputValidationError(RuntimeError):
    """저장 전·후 검증 실패. output은 바뀌지 않는다."""


@dataclass(frozen=True)
class OutputFile:
    path: str  # output 폴더 기준 상대 경로
    frame: pd.DataFrame
    approved_key: str | None  # approved_fingerprints.json의 표 이름 (없으면 None)
    expected_rows: int | None


def output_files(data: GeneratedData) -> list[OutputFile]:
    """저장할 CSV 21개. 순서도 고정(메타 파일의 순서가 매번 같도록)."""
    m, e = data.master, data.config.expected
    d, p, x = data.billing, data.payments, data.disputes
    gt_injections = pd.concat([d.gt_injections, p.gt_injections], ignore_index=True)
    return [
        # 앱 데이터 13개 (→ S5에서 DB 적재)
        OutputFile("app_data/customers.csv", m.customers, "customers", e.customers),
        OutputFile("app_data/plans.csv", m.plans, "plans", 3),
        OutputFile("app_data/plan_rates.csv", m.plan_rates, "plan_rates", 10),
        OutputFile("app_data/contracts.csv", m.contracts, "contracts", e.contracts),
        OutputFile("app_data/staff.csv", m.staff, "staff", 5),
        OutputFile("app_data/usage_records.csv", d.usage_records, "final_usage_records", e.usage_records),
        OutputFile("app_data/invoices.csv", d.invoices, "final_invoices", e.invoices),
        OutputFile("app_data/invoice_lines.csv", d.invoice_lines, "final_invoice_lines", e.invoice_lines),
        OutputFile("app_data/payments.csv", p.payments, "final_payments", None),
        OutputFile("app_data/disputes.csv", x.disputes, "disputes", sum(data.config.dispute_counts.values())),
        OutputFile("app_data/status_history.csv", x.status_history, "status_history", sum(data.config.dispute_counts.values())),
        OutputFile("app_data/detection_results.csv", pd.DataFrame(columns=DETECTION_COLUMNS), None, 0),
        OutputFile("app_data/corrections.csv", pd.DataFrame(columns=CORRECTION_COLUMNS), None, 0),
        # 정답 데이터 (평가·채점 전용)
        OutputFile("ground_truth/gt_invoice_labels.csv", x.gt_invoice_labels, "gt_invoice_labels_after_disputes", e.invoices),
        OutputFile("ground_truth/gt_injections.csv", gt_injections, None, len(d.gt_injections) + len(p.gt_injections)),
        OutputFile("ground_truth/gt_dispute_expectations.csv", x.gt_dispute_expectations, "gt_dispute_expectations", sum(data.config.dispute_counts.values())),
        # 주입 전 기준 데이터
        OutputFile("ground_truth/baseline/usage_records.csv", data.usage.usage, "usage_records", e.usage_records),
        OutputFile("ground_truth/baseline/invoices.csv", data.baseline.invoices, "baseline_invoices", e.invoices),
        OutputFile("ground_truth/baseline/invoice_lines.csv", data.baseline.invoice_lines, "baseline_invoice_lines", e.invoices * 3),
        OutputFile("ground_truth/baseline/payments.csv", p.baseline_payments, "baseline_payments", None),
    ]


def load_approved(path: Path = APPROVED_FINGERPRINTS_PATH) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 저장 전 검증 (G6: 건수, 승인 지문, T23, 정답 분리)
# ---------------------------------------------------------------------------


def validate_before_save(data: GeneratedData, approved: dict) -> list[str]:
    problems: list[str] = []
    files = output_files(data)
    for f in files:
        if f.expected_rows is not None and len(f.frame) != f.expected_rows:
            problems.append(f"{f.path}: 행 수 {len(f.frame)} ≠ 기준값 {f.expected_rows}")
        if f.approved_key and frame_fingerprint(f.frame) != approved["tables"][f.approved_key]:
            problems.append(f"{f.path}: 승인 지문({f.approved_key})과 다릅니다")
    for name, log in (("gt_injections_billing", data.billing.gt_injections), ("gt_injections_payments", data.payments.gt_injections)):
        if frame_fingerprint(log) != approved["tables"][name]:
            problems.append(f"주입 기록 {name}이(가) 승인 지문과 다릅니다")
    for path, key in ((GENERATION_CONFIG_PATH, "generation_toml_sha256"), (HOLIDAYS_CONFIG_PATH, "holidays_toml_sha256")):
        if file_sha256(path) != approved[key]:
            problems.append(f"{Path(path).name}: 승인된 설정 파일과 다릅니다")
    for f in files:
        if f.path.startswith("app_data/"):
            leaked = sorted(GROUND_TRUTH_COLUMNS & set(f.frame.columns))
            if leaked:
                problems.append(f"{f.path}: 앱 데이터에 정답 컬럼이 있습니다 {leaked}")
    by_path = {f.path: f.frame for f in files}
    log = by_path["ground_truth/gt_injections.csv"]
    for table, key, base, final in CHANGE_TRACKED:
        if not apply_changes(by_path[base], key, table, log).equals(as_text_frame(by_path[final])):
            problems.append(f"T23 재구성 실패: {table}")
    problems += [f"{r.code} {r.title}: 위반 {len(r.violations)}건" for r in run_data_checks(data) if not r.passed]
    return problems


def run_data_checks(data: GeneratedData) -> list:
    """S4 검사(무결성 T00~T20·T22-a + 정답 기반 품질 T14·T15·T17·T18·T23)를 저장할 표에 그대로 돌린다 (결정 V4)."""
    files = {f.path: f.frame for f in output_files(data)}
    app = load_app_frames({Path(p).stem: df for p, df in files.items() if p.startswith("app_data/")})
    gt = ground_truth_from_frames(
        files["ground_truth/gt_invoice_labels.csv"],
        files["ground_truth/gt_injections.csv"],
        {name: files[f"ground_truth/baseline/{name}.csv"] for name in ("usage_records", "invoices", "invoice_lines", "payments")},
    )
    return run_integrity_checks(app, IntegrityContext.from_config(data.config)) + run_quality_checks(app, gt, data.config)


# ---------------------------------------------------------------------------
# 메타 정보
# ---------------------------------------------------------------------------


def build_meta(data: GeneratedData, file_info: dict[str, dict]) -> dict:
    c = data.config
    injected = sum(c.scenario_counts.values())
    methods = _contract_methods(data.master, stage_rng(c.master_seed, "payments"))  # 결제 생성 때와 같은 난수로 재현
    return {
        "generator": {"name": "billing-check", "version": GENERATOR_VERSION},
        "master_seed": c.master_seed,
        "stage_seed_ids": STAGE_IDS,
        "as_of_date": c.as_of_date.isoformat(),
        "usage_months": list(c.usage_months),
        "timezone": "Asia/Seoul (KST, UTC+9). 모든 일시는 시간대 표시 없이 KST 기준",
        "csv_format": "UTF-8(BOM 없음), 줄바꿈 LF, 날짜 YYYY-MM-DD, 일시 YYYY-MM-DD HH:MM:SS, 빈 값은 빈칸",
        "config_files": {
            "config/generation.toml": file_sha256(GENERATION_CONFIG_PATH),
            "config/holidays_kr_2026.toml": file_sha256(HOLIDAYS_CONFIG_PATH),
        },
        "scenario_counts": {str(k): v for k, v in c.scenario_counts.items()},
        "dispute_counts": {str(k): v for k, v in c.dispute_counts.items()},
        "injection_ratio": {
            "injected": injected,
            "invoices": c.expected.invoices,
            "pct": round(injected / c.expected.invoices * 100, 2),
            "note": "테스트용 오류 주입 비율이며 실제 기업의 청구 오류율이 아니다",
        },
        "environment": {"python": platform.python_version(), "pandas": pd.__version__, "numpy": np.__version__},
        "contract_default_payment_methods": {
            "note": "생성 당시 계약별 기본 결제 수단. 결제 수단은 계약 테이블에 저장하지 않으며 결제 거래마다 기록된다. "
            "이중 결제 시나리오의 추가 거래만 다른 수단을 쓴다",
            "methods": {cid: str(methods[cid]) for cid in sorted(methods)},
        },
        "files": file_info,
        "ground_truth_note": "ground_truth 폴더는 평가·채점 전용이다. 탐지·대사·정정 엔진은 읽지 않는다",
    }


# ---------------------------------------------------------------------------
# 저장 후(다시 읽어) 검증
# ---------------------------------------------------------------------------


def _read_text(path: Path) -> pd.DataFrame:
    return pd.read_csv(io.BytesIO(path.read_bytes()), dtype=str, keep_default_na=False)


def verify_saved(folder: Path, approved: dict) -> list[str]:
    """저장된 파일만 읽어서 검증한다 (메모리의 데이터는 보지 않는다)."""
    problems: list[str] = []
    meta = json.loads((folder / META_FILE).read_text(encoding="utf-8"))
    for rel, info in meta["files"].items():
        path = folder / rel
        if not path.exists():
            problems.append(f"{rel}: 파일이 없습니다")
            continue
        if file_sha256(path) != info["sha256"]:
            problems.append(f"{rel}: 파일 해시가 메타 기록과 다릅니다")
        if len(_read_text(path)) != info["rows"]:
            problems.append(f"{rel}: 행 수가 메타 기록과 다릅니다")
        key = info.get("approved_key")
        if key and info["sha256"] != approved["tables"][key]:
            problems.append(f"{rel}: 파일 해시가 승인 지문({key})과 다릅니다")
    log = _read_text(folder / "ground_truth/gt_injections.csv")
    for table, key, base, final in CHANGE_TRACKED:
        base_df, final_df = _read_text(folder / base), _read_text(folder / final)
        if not apply_changes(base_df, key, table, log).equals(as_text_frame(final_df)):
            problems.append(f"파일 기준 T23 재구성 실패: {table}")
        if not revert_changes(final_df, key, table, log).equals(as_text_frame(base_df)):
            problems.append(f"파일 기준 T23 복원 실패: {table}")
    return problems


# ---------------------------------------------------------------------------
# 저장
# ---------------------------------------------------------------------------


def save_outputs(data: GeneratedData, out_dir: Path = OUTPUT_DIR, *, force: bool = False, approved: dict | None = None) -> dict:
    """검증 → 임시 폴더에 저장 → 다시 읽어 검증 → output 교체. 메타 정보를 돌려준다."""
    out_dir = Path(out_dir)
    if out_dir.exists() and not force:
        raise OutputExistsError(f"{out_dir}이(가) 이미 있습니다. 덮어쓰려면 force(--force)를 지정하세요. 아무것도 바꾸지 않았습니다.")
    approved = approved or load_approved()
    problems = validate_before_save(data, approved)
    if problems:
        raise OutputValidationError("저장 전 검증 실패 — 저장하지 않았습니다:\n" + "\n".join(f"- {p}" for p in problems))

    staging = out_dir.with_name(out_dir.name + ".staging")
    old = out_dir.with_name(out_dir.name + ".old")
    for leftover in (staging, old):
        if leftover.exists() and not _remove_dir(leftover):
            raise OutputExistsError(f"지난 실행이 남긴 {leftover}을(를) 지우지 못했습니다(다른 프로그램이 사용 중일 수 있음). "
                                    "직접 지운 뒤 다시 실행하세요. 아무것도 바꾸지 않았습니다.")
    try:
        file_info = {}
        for f in output_files(data):
            path = staging / f.path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(canonical_csv(f.frame))
            file_info[f.path] = {"rows": len(f.frame), "sha256": file_sha256(path)}
            if f.approved_key:
                file_info[f.path]["approved_key"] = f.approved_key
        meta = build_meta(data, file_info)
        (staging / META_FILE).write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")

        problems = verify_saved(staging, approved)
        if problems:
            raise OutputValidationError("저장 후 검증 실패 — output을 바꾸지 않았습니다:\n" + "\n".join(f"- {p}" for p in problems))

        run = {
            "generated_at": datetime.now(KST).isoformat(timespec="seconds"),
            "command": " ".join(sys.argv),
            "note": "실행 기록. 재현성 비교에서 제외되는 유일한 파일이다(설계 결정 G1)",
        }
        (staging / RUN_FILE).write_text(json.dumps(run, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    if out_dir.exists():
        out_dir.rename(old)
    staging.rename(out_dir)
    if old.exists() and not _remove_dir(old):
        # 새 output은 이미 저장·검증됐다. 옛 폴더만 남았으므로 실패가 아니라 경고로 알린다 (S12에서 찾은 버그).
        return {**meta, "leftover_old": str(old)}
    return meta


REMOVE_RETRY_SECONDS = 1.0


def _remove_dir(path: Path, attempts: int = 3) -> bool:
    """폴더를 지운다. OneDrive·백신이 잠깐 잠그면 PermissionError가 나므로 몇 번 다시 시도한다."""
    for i in range(attempts):
        try:
            shutil.rmtree(path)
            return True
        except OSError:
            if i + 1 < attempts:
                time.sleep(REMOVE_RETRY_SECONDS)
    return False


def scenario_summary(data: GeneratedData) -> dict[str, int]:
    labels = data.disputes.gt_invoice_labels
    return {str(s): int((labels["scenario_code"] == s).sum()) for s in ScenarioCode}
