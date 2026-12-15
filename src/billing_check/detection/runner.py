"""탐지 실행 (S7). 규칙 실행 순서: 청구 규칙 R01~R04 → 수납 규칙 R05·R06 → 경고 R07 (설계서 4.1).

`detect_all`은 순수 계산이다. DB 저장은 `billing_check.db.repository`가 하고, 이 파일의
`run_and_save`가 둘을 잇는다 (규칙 함수는 DB를 모른다).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time

import pandas as pd
import psycopg

from billing_check.db import repository
from billing_check.db.loader import export_app_frames
from billing_check.detection.data import DetectionData
from billing_check.detection.evidence import with_explanation
from billing_check.detection.finding import Finding
from billing_check.detection.rules import (
    r01_rate,
    r02_usage,
    r03_duplicate,
    r04_discount,
    r05_unpaid,
    r06_payment,
    r07_increase,
)
from billing_check.validation.loading import LoadedData, load_app_frames

BILLING_RULES = (r01_rate.detect, r02_usage.detect, r03_duplicate.detect, r04_discount.detect)
COLLECTION_RULES = (r05_unpaid.detect, r06_payment.detect)
DETECTED_AT_TIME = time(9, 0)  # 탐지 시각 = 기준일 09:00 (결정 D6)


class DetectionSourceError(RuntimeError):
    """탐지에 쓸 데이터가 형식 검사를 통과하지 못했다."""


def detect_all(data: DetectionData) -> list[Finding]:
    billing = [f for rule in BILLING_RULES for f in rule(data)]
    collection = [f for rule in COLLECTION_RULES for f in rule(data)]
    warnings = r07_increase.detect(data, billing)
    return [with_explanation(f) for f in sorted(billing + collection + warnings, key=Finding.sort_key)]


def detected_at(data: DetectionData) -> datetime:
    return datetime.combine(data.as_of_date, DETECTED_AT_TIME)


def data_from_loaded(loaded: LoadedData, as_of_date) -> DetectionData:
    if len(loaded.format_violations):
        raise DetectionSourceError(f"입력 데이터 형식 오류 {len(loaded.format_violations)}건 — 먼저 데이터 검사를 하세요")
    return DetectionData(loaded.tables, as_of_date)


def data_from_db(conn: psycopg.Connection, as_of_date) -> DetectionData:
    return data_from_loaded(load_app_frames(export_app_frames(conn)), as_of_date)


@dataclass
class RunResult:
    run_id: str
    findings: list[Finding]
    detection_ids: list[str]


def run_and_save(conn: psycopg.Connection, as_of_date) -> RunResult:
    """DB에서 읽어 탐지하고, 새 실행 번호로 detection_results에 추가한다 (이전 결과는 그대로)."""
    data = data_from_db(conn, as_of_date)
    findings = detect_all(data)
    run_id, ids = repository.save_run(conn, findings, as_of_date=as_of_date, detected_at=detected_at(data))
    return RunResult(run_id, findings, ids)


def findings_frame(findings: list[Finding]) -> pd.DataFrame:
    return pd.DataFrame([{
        "rule_code": f.rule_code.value, "invoice_id": f.invoice_id, "line_id": f.line_id,
        "finding_type": f.finding_type.value, "severity": f.severity.value, "expected_value": f.expected_value,
        "actual_value": f.actual_value, "impact_amount": f.impact_amount,
        "explanation": f.evidence.get("explanation", ""),
    } for f in findings], columns=["rule_code", "invoice_id", "line_id", "finding_type", "severity", "expected_value",
                                   "actual_value", "impact_amount", "explanation"])
