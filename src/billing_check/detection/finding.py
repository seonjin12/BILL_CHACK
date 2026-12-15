"""탐지 결과 한 건 (detection_results 한 행이 될 내용, 설계서 STEP 2 ⑪)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from billing_check.codes import RULE_FINDING, RULE_SEVERITY, FindingType, RuleCode, Severity


@dataclass(frozen=True)
class Finding:
    rule_code: RuleCode
    invoice_id: str
    impact_amount: int  # 청구 규칙: 청구액 − 재계산 금액(+과다 / −과소), 수납: 수납액 − 청구액, 경고: 0
    evidence: dict[str, Any] = field(default_factory=dict)
    line_id: str | None = None  # 항목 단위 규칙(R01·R02)은 필수, R03은 나중에 들어간 중복 줄
    expected_value: str | None = None
    actual_value: str | None = None

    def __post_init__(self):
        if not isinstance(self.impact_amount, int) or isinstance(self.impact_amount, bool):
            raise TypeError(f"impact_amount는 정수여야 합니다: {self.impact_amount!r}")
        if self.rule_code in (RuleCode.R01, RuleCode.R02) and not self.line_id:
            raise ValueError(f"{self.rule_code}는 항목 단위 규칙이라 line_id가 필요합니다")
        if self.severity is Severity.WARNING and self.impact_amount != 0:
            raise ValueError("경고(WARNING)의 금액 영향은 0이어야 합니다")

    @property
    def finding_type(self) -> FindingType:
        return RULE_FINDING[self.rule_code]

    @property
    def severity(self) -> Severity:
        return RULE_SEVERITY[self.rule_code]

    def sort_key(self) -> tuple:
        return (self.rule_code.value, self.invoice_id, self.line_id or "")
