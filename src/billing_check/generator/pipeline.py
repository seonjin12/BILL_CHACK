"""가상 데이터 생성 파이프라인 — S3-a ~ S3-f를 정해진 순서로 실행한다 (설계서 5.1 1~6단계).

각 단계는 앞 단계 결과를 읽기만 하고 새 결과를 돌려준다. 파일 저장은 writer.py가 맡는다.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from billing_check.config import GenerationConfig, load_generation_config, load_holidays
from billing_check.generator.disputes import DisputeResult, generate_disputes
from billing_check.generator.injection import InjectionResult, inject_billing_scenarios
from billing_check.generator.invoicing import InvoicingResult, price_normal_invoices
from billing_check.generator.master import MasterData, build_master_data
from billing_check.generator.payments import PaymentResult, generate_payments
from billing_check.generator.usage import UsageResult, generate_usage


@dataclass
class GeneratedData:
    config: GenerationConfig
    holidays: dict[date, str]
    master: MasterData  # S3-a 기준 정보
    usage: UsageResult  # S3-b ① 기준 사용량
    baseline: InvoicingResult  # S3-c 정상 청구서·청구 상세 (주입 전)
    billing: InjectionResult  # S3-d 청구 오류·실사용 급증 주입 후
    payments: PaymentResult  # S3-e 결제 + 수납 시나리오
    disputes: DisputeResult  # S3-f 이의제기 + 정답 완성


def run_pipeline(config: GenerationConfig | None = None, holidays: dict[date, str] | None = None) -> GeneratedData:
    config = config or load_generation_config()
    holidays = holidays if holidays is not None else load_holidays()
    master = build_master_data(config)
    usage = generate_usage(config, master)
    baseline = price_normal_invoices(config, master, usage.usage)
    billing = inject_billing_scenarios(config, master, usage.usage, baseline)
    payments = generate_payments(config, master, billing)
    disputes = generate_disputes(config, billing, payments, holidays)
    return GeneratedData(config, holidays, master, usage, baseline, billing, payments, disputes)
