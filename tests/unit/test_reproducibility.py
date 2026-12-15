"""재현성과 기준 데이터 보존.

1. 지문 함수가 내용 변화를 정확히 잡는지
2. 완전히 새로 띄운 파이썬 프로세스에서 다시 만들어도 같은 데이터가 나오는지 (메모리 상태에 기대지 않음)
3. 승인된 생성 결과의 지문(tests/fixtures/approved_fingerprints.json)과 지금 결과가 같은지
   → 나중에 S3-c 이후 코드를 고치다가 기준 데이터가 실수로 바뀌면 여기서 실패한다
4. 생성 함수가 입력 데이터(앞 단계 결과)를 고치지 않는지
"""

import json
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

from billing_check.config import (
    GENERATION_CONFIG_PATH,
    HOLIDAYS_CONFIG_PATH,
    load_generation_config,
)
from billing_check.fingerprint import file_sha256, frame_fingerprint
from billing_check.generator.master import build_master_data
from billing_check.generator.usage import generate_usage

APPROVED = json.loads((Path(__file__).parents[1] / "fixtures" / "approved_fingerprints.json").read_text(encoding="utf-8"))

FINGERPRINT_SCRIPT = """
import json
from billing_check.config import load_generation_config, load_holidays
from billing_check.fingerprint import frame_fingerprint
from billing_check.generator.disputes import generate_disputes
from billing_check.generator.master import build_master_data
from billing_check.generator.usage import generate_usage
from billing_check.generator.invoicing import price_normal_invoices
from billing_check.generator.injection import inject_billing_scenarios
from billing_check.generator.payments import generate_payments
c = load_generation_config(); m = build_master_data(c); u = generate_usage(c, m)
r = price_normal_invoices(c, m, u.usage)
d = inject_billing_scenarios(c, m, u.usage, r)
p = generate_payments(c, m, d)
x = generate_disputes(c, d, p, load_holidays())
tables = {"plans": m.plans, "plan_rates": m.plan_rates, "staff": m.staff,
          "customers": m.customers, "contracts": m.contracts, "usage_records": u.usage,
          "baseline_invoices": r.invoices, "baseline_invoice_lines": r.invoice_lines,
          "gt_invoice_labels_baseline": r.gt_invoice_labels,
          "final_usage_records": d.usage_records, "final_invoices": d.invoices,
          "final_invoice_lines": d.invoice_lines,
          "gt_invoice_labels_after_billing_injection": d.gt_invoice_labels,
          "gt_injections_billing": d.gt_injections,
          "baseline_payments": p.baseline_payments, "final_payments": p.payments,
          "gt_invoice_labels_after_payments": p.gt_invoice_labels,
          "gt_injections_payments": p.gt_injections,
          "disputes": x.disputes, "status_history": x.status_history,
          "gt_invoice_labels_after_disputes": x.gt_invoice_labels,
          "gt_dispute_expectations": x.gt_dispute_expectations}
print(json.dumps({k: frame_fingerprint(v) for k, v in tables.items()}))
"""


@pytest.fixture(scope="module")
def generated(pipeline_data):
    d = pipeline_data  # 공유 생성 결과 (S4 결정 V6)
    master, usage, invoicing, injected, payments, disputes = d.master, d.usage, d.baseline, d.billing, d.payments, d.disputes
    return {
        "disputes": disputes.disputes,  # S3-f: 이의제기·접수 이력·정답
        "status_history": disputes.status_history,
        "gt_invoice_labels_after_disputes": disputes.gt_invoice_labels,
        "gt_dispute_expectations": disputes.gt_dispute_expectations,
        "baseline_payments": payments.baseline_payments,  # S3-e: 수납 시나리오 주입 전 기준
        "final_payments": payments.payments,
        "gt_invoice_labels_after_payments": payments.gt_invoice_labels,
        "gt_injections_payments": payments.gt_injections,
        "final_usage_records": injected.usage_records,  # S3-d: 오류·시나리오 주입 후 최종
        "final_invoices": injected.invoices,
        "final_invoice_lines": injected.invoice_lines,
        "gt_invoice_labels_after_billing_injection": injected.gt_invoice_labels,
        "gt_injections_billing": injected.gt_injections,
        "plans": master.plans,
        "plan_rates": master.plan_rates,
        "staff": master.staff,
        "customers": master.customers,
        "contracts": master.contracts,
        "usage_records": usage.usage,
        "baseline_invoices": invoicing.invoices,  # S3-c: 오류 주입 전 기준
        "baseline_invoice_lines": invoicing.invoice_lines,
        "gt_invoice_labels_baseline": invoicing.gt_invoice_labels,
    }


class TestFingerprint:
    def test_same_content_same_fingerprint(self):
        a = pd.DataFrame({"x": [1, 2], "y": ["a", "b"]})
        assert frame_fingerprint(a) == frame_fingerprint(a.copy())

    @pytest.mark.parametrize(
        "changed",
        [
            pd.DataFrame({"x": [1, 3], "y": ["a", "b"]}),  # 값 하나
            pd.DataFrame({"x": [2, 1], "y": ["b", "a"]}),  # 행 순서
            pd.DataFrame({"y": ["a", "b"], "x": [1, 2]}),  # 열 순서
            pd.DataFrame({"x": [1, 2, 3], "y": ["a", "b", "c"]}),  # 행 추가
        ],
    )
    def test_any_change_changes_fingerprint(self, changed):
        base = pd.DataFrame({"x": [1, 2], "y": ["a", "b"]})
        assert frame_fingerprint(base) != frame_fingerprint(changed)


class TestReproducibility:
    def test_fresh_processes_produce_identical_data(self, generated):
        # 새 파이썬 프로세스 2개에서 처음부터 다시 생성 → 서로 같고, 이 프로세스 결과와도 같다
        runs = [
            json.loads(subprocess.run([sys.executable, "-c", FINGERPRINT_SCRIPT], capture_output=True, text=True, check=True).stdout)
            for _ in range(2)
        ]
        here = {k: frame_fingerprint(v) for k, v in generated.items()}
        assert runs[0] == runs[1] == here

    def test_holiday_config_is_the_recorded_one(self):
        # 공휴일 설정 파일(S3-f)도 기록된 지문과 같다
        assert file_sha256(HOLIDAYS_CONFIG_PATH) == APPROVED["holidays_toml_sha256"]

    def test_generation_config_is_the_approved_one(self):
        # 시드·건수 등 생성 규칙 설정 파일이 승인 당시와 같다
        assert file_sha256(GENERATION_CONFIG_PATH) == APPROVED["generation_toml_sha256"]

    @pytest.mark.parametrize("table", list(APPROVED["tables"]))
    def test_matches_approved_baseline(self, generated, table):
        assert frame_fingerprint(generated[table]) == APPROVED["tables"][table], (
            f"{table}이(가) 승인된 기준 데이터와 다릅니다. 의도한 변경이라면 검토·승인 후 approved_fingerprints.json을 갱신하세요."
        )


class TestInputsAreNotModified:
    def test_usage_generation_does_not_touch_master_data(self):
        config = load_generation_config()
        master = build_master_data(config)
        before = {name: frame_fingerprint(getattr(master, name)) for name in ("plans", "plan_rates", "staff", "customers", "contracts")}
        generate_usage(config, master)
        after = {name: frame_fingerprint(getattr(master, name)) for name in before}
        assert before == after
