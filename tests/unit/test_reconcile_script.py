"""scripts/reconcile.py — 파일 입력으로 실행 (DB 불필요)."""

import os
import subprocess
import sys

from billing_check.config import PROJECT_ROOT


def run(*args):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    return subprocess.run([sys.executable, str(PROJECT_ROOT / "scripts" / "reconcile.py"), *args],
                          capture_output=True, text=True, encoding="utf-8", env=env, check=False)


def test_file_source_writes_report_and_keeps_data(saved_output, tmp_path):
    import shutil

    out = tmp_path / "output"
    shutil.copytree(saved_output / "app_data", out / "app_data")
    before = {p.name: p.read_bytes() for p in (out / "app_data").iterdir()}
    r = run("--output", str(out))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "완납 1,176, 납부 대기 46, 미결제 16, 결제 부족 6, 결제 초과 6" in r.stdout
    report = (out / "reports" / "reconciliation_report.md").read_text(encoding="utf-8")
    assert "확인이 필요한 청구서 (28건" in report
    assert "INV-202609-00100" in report  # 미결제 예
    assert "scenario" not in report and "expected" not in report  # 정답 정보 없음
    assert {p.name: p.read_bytes() for p in (out / "app_data").iterdir()} == before


def test_missing_data_exits_2(tmp_path):
    r = run("--output", str(tmp_path / "nothing"))
    assert r.returncode == 2 and "[중단]" in r.stdout
