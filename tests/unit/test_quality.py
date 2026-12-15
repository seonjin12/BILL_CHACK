"""S4 정답 기반 품질 검사(generator/quality.py), 저장 파이프라인 연결(V4), validate_data.py 명령."""

import copy
import json
import os
import shutil
import subprocess
import sys

import pytest

from billing_check.config import PROJECT_ROOT
from billing_check.fingerprint import file_sha256
from billing_check.generator import writer
from billing_check.generator.quality import load_ground_truth, run_quality_checks
from billing_check.generator.writer import OutputValidationError, save_outputs
from billing_check.validation.integrity import CheckResult
from billing_check.validation.loading import VIOLATION_COLUMNS, load_app_data

SCRIPT = PROJECT_ROOT / "scripts" / "validate_data.py"
UTF8_ENV = {**os.environ, "PYTHONIOENCODING": "utf-8"}


@pytest.fixture(scope="module")
def app(saved_output):
    return load_app_data(saved_output / "app_data")


@pytest.fixture(scope="module")
def gt(saved_output):
    return load_ground_truth(saved_output / "ground_truth")


def failing(app, gt, config) -> set[str]:
    return {r.code for r in run_quality_checks(app, gt, config) if not r.passed}


def invoice_where(gt, scenario, overdue: bool, app, config):
    inv = app.tables["invoices"].set_index("invoice_id")
    ids = gt.labels.loc[gt.labels["scenario_code"] == scenario, "invoice_id"]
    return next(i for i in ids if (inv.at[i, "due_date"] < config.as_of_date) == overdue)


# ---------------------------------------------------------------------------
# 정상 데이터
# ---------------------------------------------------------------------------


def test_saved_files_pass(app, gt, pipeline_data):
    results = run_quality_checks(app, gt, pipeline_data.config)
    assert [r.code for r in results] == ["T14", "T15", "T17", "T18", "T23"]
    assert all(r.passed for r in results)


# ---------------------------------------------------------------------------
# 망가뜨린 데이터 — 실패해야 하는 검사의 정확한 집합
# ---------------------------------------------------------------------------


class TestBrokenData:
    def test_t14_normal_invoice_amount_changed(self, app, gt, pipeline_data):
        cfg = pipeline_data.config
        iid = invoice_where(gt, "NORMAL", overdue=False, app=app, config=cfg)  # 10월분(납부 대기) → T17 영향 없음
        broken = copy.deepcopy(app)
        inv = broken.tables["invoices"]
        inv.loc[inv["invoice_id"] == iid, "total_amount"] += 1
        assert failing(broken, gt, cfg) == {"T14", "T23"}  # 기록 없는 변경이라 T23도

    def test_t15_wrong_ground_truth_amount(self, app, gt, pipeline_data):
        broken = copy.deepcopy(gt)
        broken.labels.loc[0, "correct_total_amount"] += 1
        assert failing(app, broken, pipeline_data.config) == {"T15"}

    def test_t17_normal_overdue_payment_short(self, app, gt, pipeline_data):
        cfg = pipeline_data.config
        iid = invoice_where(gt, "NORMAL", overdue=True, app=app, config=cfg)
        broken = copy.deepcopy(app)
        p = broken.tables["payments"]
        i = p.index[(p["invoice_id"] == iid) & (p["payment_status"] == "SUCCESS")][0]
        p.loc[i, "payment_amount"] -= 1
        assert failing(broken, gt, cfg) == {"T17", "T23"}

    def test_t18_label_scenario_changed(self, app, gt, pipeline_data):
        broken = copy.deepcopy(gt)
        i = broken.labels.index[broken.labels["scenario_code"] == "NORMAL"][0]
        broken.labels.loc[i, "scenario_code"] = "RATE_ERROR"
        assert failing(app, broken, pipeline_data.config) == {"T18"}

    def test_t18_injection_log_mismatch(self, app, gt, pipeline_data):
        broken = copy.deepcopy(gt)
        broken.injections.loc[0, "scenario_code"] = "USAGE_ERROR"  # 주입 1건이 시나리오 2개가 됨
        assert "T18" in failing(app, broken, pipeline_data.config)

    def test_t23_baseline_changed(self, app, gt, pipeline_data):
        broken = copy.deepcopy(gt)
        broken.baseline["usage_records"].loc[0, "quantity"] = "1"
        assert failing(app, broken, pipeline_data.config) == {"T23"}


# ---------------------------------------------------------------------------
# 저장 파이프라인 연결 (V4)
# ---------------------------------------------------------------------------


class TestWriterHook:
    def test_pre_save_runs_s4_checks(self, pipeline_data):
        codes = [r.code for r in writer.run_data_checks(pipeline_data)]
        assert codes[:2] == ["T00", "T22-a"] and codes[-5:] == ["T14", "T15", "T17", "T18", "T23"] and len(codes) == 21

    def test_failed_s4_check_blocks_saving(self, pipeline_data, tmp_path, monkeypatch):
        import pandas as pd

        bad = CheckResult("T09", "유효 계약-월마다 청구서 1건", pd.DataFrame([{c: "x" for c in VIOLATION_COLUMNS}]))
        monkeypatch.setattr(writer, "run_data_checks", lambda _data: [bad])
        folder = tmp_path / "output"
        with pytest.raises(OutputValidationError, match="T09"):
            save_outputs(pipeline_data, folder)
        assert not folder.exists() and not folder.with_name("output.staging").exists()

    def test_tampered_data_caught_by_s4_as_well(self, pipeline_data):
        tampered = copy.deepcopy(pipeline_data)
        c = tampered.master.contracts
        c.loc[c["contract_status"] == "TERMINATED", "contract_status"] = "ACTIVE"
        problems = writer.validate_before_save(tampered, writer.load_approved())
        assert any(p.startswith("T07") for p in problems)


# ---------------------------------------------------------------------------
# validate_data.py 명령
# ---------------------------------------------------------------------------


def run_script(folder):
    return subprocess.run([sys.executable, str(SCRIPT), "--output", str(folder)], check=False,
                          capture_output=True, text=True, encoding="utf-8", env=UTF8_ENV)


def data_hashes(folder):
    return {p.relative_to(folder).as_posix(): file_sha256(p) for d in ("app_data", "ground_truth") for p in (folder / d).rglob("*") if p.is_file()}


class TestValidateScript:
    def test_pass_and_read_only(self, saved_output, tmp_path):
        folder = tmp_path / "output"
        shutil.copytree(saved_output, folder)
        before = data_hashes(folder)
        done = run_script(folder)
        assert done.returncode == 0, done.stdout + done.stderr
        assert "21 / 21 통과" in done.stdout
        report = (folder / "reports" / "integrity_report.md").read_text(encoding="utf-8")
        assert "**21 / 21 통과**" in report and "KST" in report
        assert data_hashes(folder) == before  # 데이터 파일은 읽기만

    def test_broken_file_fails_with_report(self, saved_output, tmp_path):
        folder = tmp_path / "output"
        shutil.copytree(saved_output, folder)
        path = folder / "app_data" / "invoices.csv"
        lines = path.read_text(encoding="utf-8").split("\n")
        cells = lines[1].split(",")
        cells[13] = str(int(cells[13]) + 1)  # total_amount +1
        lines[1] = ",".join(cells)
        path.write_text("\n".join(lines), encoding="utf-8", newline="\n")
        done = run_script(folder)
        assert done.returncode == 1
        report = (folder / "reports" / "integrity_report.md").read_text(encoding="utf-8")
        assert "| T13 |" in report and "❌ 실패" in report and "INV-202605-00001" in report

    def test_missing_output(self, tmp_path):
        assert run_script(tmp_path / "nothing").returncode == 2

    def test_report_lists_all_codes(self, saved_output, tmp_path):
        folder = tmp_path / "output"
        shutil.copytree(saved_output, folder)
        run_script(folder)
        report = (folder / "reports" / "integrity_report.md").read_text(encoding="utf-8")
        for code in ["T00", "T22-a", "T01", "T04", "T09", "T13", "T20", "T14", "T15", "T17", "T18", "T23"]:
            assert f"| {code} |" in report, code
        json.dumps(report)  # 문자열로 직렬화 가능
