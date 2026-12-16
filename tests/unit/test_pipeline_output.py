"""S3-g 파일 저장 — review_log "S3-g" 완료 기준 10가지.

테스트는 임시 폴더에만 저장한다(G9). 프로젝트의 output/ 폴더는 건드리지 않는다.
"""

import copy
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

from billing_check.config import OUTPUT_DIR, PROJECT_ROOT
from billing_check.fingerprint import file_sha256, frame_fingerprint
from billing_check.generator import writer
from billing_check.generator.changes import apply_changes, as_text_frame, revert_changes
from billing_check.generator.writer import (
    CHANGE_TRACKED,
    GROUND_TRUTH_COLUMNS,
    META_FILE,
    RUN_FILE,
    OutputExistsError,
    OutputValidationError,
    load_approved,
    output_files,
    save_outputs,
)

DESIGN_DOC = PROJECT_ROOT / "docs" / "BILLING_CHECK_데이터설계서.md"
# 스크립트의 한글 출력을 UTF-8로 받는다 (Windows 기본 출력 인코딩은 CP949)
UTF8_ENV = {**os.environ, "PYTHONIOENCODING": "utf-8"}
SCRIPT = PROJECT_ROOT / "scripts" / "generate_data.py"
APP_TABLES = [
    "customers", "plans", "plan_rates", "contracts", "staff", "usage_records", "invoices",
    "invoice_lines", "payments", "disputes", "detection_results", "corrections", "status_history",
]
EXPECTED_ROWS = {
    "app_data/customers.csv": 100, "app_data/plans.csv": 3, "app_data/plan_rates.csv": 10,
    "app_data/contracts.csv": 115, "app_data/staff.csv": 5, "app_data/usage_records.csv": 2500,
    "app_data/invoices.csv": 1250, "app_data/invoice_lines.csv": 3760, "app_data/payments.csv": 1243,
    "app_data/disputes.csv": 15, "app_data/status_history.csv": 15,
    "app_data/detection_results.csv": 0, "app_data/corrections.csv": 0,
    "ground_truth/gt_invoice_labels.csv": 1250, "ground_truth/gt_injections.csv": 402,
    "ground_truth/gt_dispute_expectations.csv": 15,
    "ground_truth/baseline/usage_records.csv": 2500, "ground_truth/baseline/invoices.csv": 1250,
    "ground_truth/baseline/invoice_lines.csv": 3750, "ground_truth/baseline/payments.csv": 1245,
}


def read_text(path: Path) -> pd.DataFrame:
    return pd.read_csv(path, dtype=str, keep_default_na=False)


def design_columns() -> dict[str, list[str]]:
    """설계서 STEP 1 '1.2 테이블별 컬럼' 표에서 테이블별 컬럼 이름을 읽는다."""
    text = DESIGN_DOC.read_text(encoding="utf-8")
    section = text[text.index("### 1.2 테이블별 컬럼"): text.index("### 1.3 테이블 간 관계")]
    columns: dict[str, list[str]] = {}
    for block in re.split(r"\n#### ", section)[1:]:
        table = re.match(r"[①-⑬] (\w+)", block).group(1)
        columns[table] = re.findall(r"^\| ([a-z_]+) \| [A-Z]", block, flags=re.MULTILINE)
    return columns


@pytest.fixture(scope="module")
def data(pipeline_data):
    return pipeline_data  # 공유 생성 결과 (S4 결정 V6)


@pytest.fixture(scope="module")
def out(saved_output):
    return saved_output


@pytest.fixture(scope="module")
def approved():
    return load_approved()


@pytest.fixture(scope="module")
def meta(out):
    return json.loads((out / META_FILE).read_text(encoding="utf-8"))


# 1·2. 파일과 행 수 ------------------------------------------------------------


def test_all_files_written(out):
    written = {p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()}
    assert written == set(EXPECTED_ROWS) | {META_FILE, RUN_FILE}


@pytest.mark.parametrize("rel", list(EXPECTED_ROWS))
def test_row_counts(out, rel):
    assert len(read_text(out / rel)) == EXPECTED_ROWS[rel]


# 3. 파일 해시 = 승인 지문 ----------------------------------------------------------


def test_file_hash_equals_approved_fingerprint(out, approved, data):
    mapped = [f for f in output_files(data) if f.approved_key]
    assert len(mapped) == 17
    for f in mapped:
        assert file_sha256(out / f.path) == approved["tables"][f.approved_key], f.path


def test_injection_log_parts_equal_approved(out, approved):
    log = pd.read_csv(out / "ground_truth/gt_injections.csv", dtype=str, keep_default_na=False)
    assert list(log["change_seq"].astype(int)) == list(range(1, 403))
    billing, payments = log.iloc[:374].reset_index(drop=True), log.iloc[374:].reset_index(drop=True)
    assert frame_fingerprint(billing) == approved["tables"]["gt_injections_billing"]
    assert frame_fingerprint(payments) == approved["tables"]["gt_injections_payments"]


# 4. 파일만 읽어서 T23 ---------------------------------------------------------------


@pytest.mark.parametrize("table,key,base,final", CHANGE_TRACKED, ids=[t[0] for t in CHANGE_TRACKED])
def test_t23_from_files(out, table, key, base, final):
    log = read_text(out / "ground_truth/gt_injections.csv")
    base_df, final_df = read_text(out / base), read_text(out / final)
    pd.testing.assert_frame_equal(apply_changes(base_df, key, table, log), as_text_frame(final_df))
    pd.testing.assert_frame_equal(revert_changes(final_df, key, table, log), as_text_frame(base_df))


# 5. 컬럼·정답 분리 -------------------------------------------------------------------


@pytest.mark.parametrize("table", APP_TABLES)
def test_app_columns_equal_design_step1(out, table):
    assert list(read_text(out / f"app_data/{table}.csv").columns) == design_columns()[table]


def test_design_has_thirteen_tables():
    assert sorted(design_columns()) == sorted(APP_TABLES)


def test_no_ground_truth_in_app_data(out):
    for path in (out / "app_data").glob("*.csv"):
        assert not GROUND_TRUTH_COLUMNS & set(read_text(path).columns), path.name
    assert not any(p.name.startswith("gt_") for p in (out / "app_data").iterdir())
    assert {p.name for p in out.iterdir()} == {"app_data", "ground_truth", RUN_FILE}


# 6. 메타 정보 ------------------------------------------------------------------------


def test_meta_keys(meta):
    required = {"generator", "master_seed", "stage_seed_ids", "as_of_date", "usage_months", "timezone", "csv_format",
                "config_files", "scenario_counts", "dispute_counts", "injection_ratio", "environment",
                "contract_default_payment_methods", "files", "ground_truth_note"}
    assert required <= set(meta)
    assert meta["master_seed"] == 20261120 and meta["as_of_date"] == "2026-11-20"
    assert "KST" in meta["timezone"]
    assert meta["injection_ratio"]["pct"] == 6.24 and "테스트용" in meta["injection_ratio"]["note"]
    assert "generated_at" not in json.dumps(meta)  # 실행 일시는 메타에 없다 (G1)


def test_meta_file_hashes_match_files(out, meta):
    assert set(meta["files"]) == set(EXPECTED_ROWS)
    for rel, info in meta["files"].items():
        assert file_sha256(out / rel) == info["sha256"], rel
        assert info["rows"] == EXPECTED_ROWS[rel], rel


def test_meta_config_hashes_are_approved(meta, approved):
    assert meta["config_files"]["config/generation.toml"] == approved["generation_toml_sha256"]
    assert meta["config_files"]["config/holidays_kr_2026.toml"] == approved["holidays_toml_sha256"]


def test_contract_default_methods_match_payments(out, meta):
    methods = meta["contract_default_payment_methods"]["methods"]
    assert len(methods) == 115 and set(methods.values()) == {"BANK_TRANSFER", "CARD", "AUTO_DEBIT"}
    pay, inv = read_text(out / "ground_truth/baseline/payments.csv"), read_text(out / "app_data/invoices.csv")
    pay = pay.merge(inv[["invoice_id", "contract_id"]], on="invoice_id")
    assert (pay["payment_method"] == pay["contract_id"].map(methods)).all()  # 기준 결제는 모두 기본 수단


# CSV 형식 (G3) ------------------------------------------------------------------------


@pytest.mark.parametrize("rel", list(EXPECTED_ROWS))
def test_csv_format(out, rel):
    raw = (out / rel).read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")  # BOM 없음
    assert b"\r\n" not in raw  # LF
    raw.decode("utf-8")


def test_run_file(out):
    run = json.loads((out / RUN_FILE).read_text(encoding="utf-8"))
    assert run["generated_at"].endswith("+09:00")


# 7. 재현성: 새 프로세스로 두 번 실행 → 실행 기록을 뺀 모든 파일이 바이트 단위로 같다 --------------


def test_script_runs_are_byte_identical(out, tmp_path):
    folders = []
    for i in (1, 2):
        folder = tmp_path / f"run{i}"
        done = subprocess.run([sys.executable, str(SCRIPT), "--output", str(folder)], check=False, capture_output=True, text=True, encoding="utf-8", env=UTF8_ENV)
        assert done.returncode == 0, done.stdout + done.stderr
        folders.append(folder)

    def files(folder):
        return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file() and p.name != RUN_FILE}

    assert files(folders[0]) == files(folders[1]) == files(out)


# 8. 안전성 ---------------------------------------------------------------------------


def snapshot(folder: Path) -> dict[str, str]:
    return {p.relative_to(folder).as_posix(): file_sha256(p) for p in folder.rglob("*") if p.is_file()}


def test_existing_output_without_force_is_untouched(data, out):
    before = snapshot(out)
    with pytest.raises(OutputExistsError):
        save_outputs(data, out)
    assert snapshot(out) == before


def test_script_refuses_without_force(out):
    before = snapshot(out)
    done = subprocess.run([sys.executable, str(SCRIPT), "--output", str(out)], check=False, capture_output=True, text=True, encoding="utf-8", env=UTF8_ENV)
    assert done.returncode == 2 and "--force" in done.stdout
    assert snapshot(out) == before


def test_failed_pre_check_changes_nothing(data, out, monkeypatch):
    before = snapshot(out)
    monkeypatch.setattr(writer, "validate_before_save", lambda *_: ["일부러 실패"])
    with pytest.raises(OutputValidationError, match="저장하지 않았습니다"):
        save_outputs(data, out, force=True)
    assert snapshot(out) == before


def test_failed_post_check_changes_nothing(data, out, monkeypatch):
    before = snapshot(out)
    monkeypatch.setattr(writer, "verify_saved", lambda *_: ["일부러 실패"])
    with pytest.raises(OutputValidationError, match="바꾸지 않았습니다"):
        save_outputs(data, out, force=True)
    assert snapshot(out) == before
    assert not out.with_name(out.name + ".staging").exists()  # 임시 폴더도 남지 않는다


def test_force_rebuild_gives_same_files(data, tmp_path):
    folder = tmp_path / "output"
    save_outputs(data, folder)
    first = {k: v for k, v in snapshot(folder).items() if k != RUN_FILE}
    save_outputs(data, folder, force=True)
    assert {k: v for k, v in snapshot(folder).items() if k != RUN_FILE} == first
    assert not folder.with_name("output.old").exists()


def test_locked_old_folder_does_not_fail_saved_output(data, tmp_path, monkeypatch):
    """S12에서 찾은 버그: OneDrive가 옛 폴더를 잠그면 새 output은 이미 저장됐는데도 rmtree 오류로 명령이 실패했다.
    새 output은 그대로 두고, 지우지 못한 옛 폴더는 경고로 알려야 한다."""
    folder = tmp_path / "output"
    save_outputs(data, folder)
    first = {k: v for k, v in snapshot(folder).items() if k != RUN_FILE}
    real_rmtree = writer.shutil.rmtree

    def locked(path, *args, **kwargs):
        if Path(path).name == "output.old" and not kwargs.get("ignore_errors"):
            raise PermissionError(5, "액세스가 거부되었습니다", str(path))
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(writer.shutil, "rmtree", locked)
    monkeypatch.setattr(writer, "REMOVE_RETRY_SECONDS", 0)
    meta = save_outputs(data, folder, force=True)
    assert {k: v for k, v in snapshot(folder).items() if k != RUN_FILE} == first  # 새 output은 정상 저장
    assert meta["leftover_old"] == str(folder.with_name("output.old"))           # 지우지 못한 폴더를 알려 줌


def test_pre_check_catches_tampered_data(data, approved):
    tampered = copy.deepcopy(data)
    tampered.billing.invoices.loc[0, "total_amount"] += 1  # 승인 데이터와 1원 다름
    problems = writer.validate_before_save(tampered, approved)
    assert any("승인 지문" in p for p in problems) and any("T23" in p for p in problems)


def test_project_output_folder_untouched_by_tests():
    # 테스트는 프로젝트 output/을 만들거나 바꾸지 않는다 — 이 테스트는 위치만 확인
    assert OUTPUT_DIR == PROJECT_ROOT / "output"
