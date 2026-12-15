"""코드값과 업무 규칙 상수.

데이터 설계서 v1.0 STEP 2(허용값), STEP 3(업무 규칙), STEP 4(오류 분류)를 한곳에 모은다.
다른 모듈은 "ISSUED" 같은 문자열을 직접 쓰지 말고 이 파일의 상수를 쓴다.
문자열을 여러 곳에 타이핑하면 한 글자만 틀려도 비교가 조용히 실패하기 때문이다.

StrEnum은 값이 문자열인 열거형이다. `InvoiceStatus.ISSUED == "ISSUED"`가 참이므로
CSV·DB·pandas에 그대로 저장하고 비교할 수 있다.
"""

from __future__ import annotations

from enum import StrEnum

# ---------------------------------------------------------------------------
# 업무 규칙 상수 (설계서 STEP 3, STEP 4)
# ---------------------------------------------------------------------------

VAT_PCT = 10
"""부가세율(%). 부가세 = floor(공급가액 × 10 / 100)"""

ALLOWED_DISCOUNT_PCTS = (0, 5, 10, 15)
"""계약 할인율 허용값(%)"""

SPIKE_RATIO_PCT = 150
"""R07 비정상 증가: 당월 청구액이 전월의 150% 이상"""

SPIKE_MIN_INCREASE_KRW = 50_000
"""R07 비정상 증가: 증가액이 50,000원 이상 (비율 조건과 함께 만족해야 함)"""

PAYMENT_TOLERANCE_KRW = 0
"""결제 대사 허용 오차. 원 단위까지 일치해야 한다"""

SYSTEM_STAFF_ID = "SYSTEM"
"""시스템이 자동으로 바꾼 상태의 변경자 ID (staff 테이블에 SYSTEM 행이 있다)"""


# ---------------------------------------------------------------------------
# 기준 정보 (customers, plans, plan_rates, contracts, staff)
# ---------------------------------------------------------------------------


class CustomerType(StrEnum):
    ENTERPRISE = "ENTERPRISE"  # 대기업
    SMB = "SMB"  # 중소기업
    STARTUP = "STARTUP"  # 스타트업


class CustomerStatus(StrEnum):
    ACTIVE = "ACTIVE"
    CHURNED = "CHURNED"  # 모든 계약이 종료된 고객


class PlanId(StrEnum):
    BASIC = "BASIC"
    STANDARD = "STANDARD"
    PREMIUM = "PREMIUM"


class ChargeItem(StrEnum):
    """과금 항목. 청구서 1건 = 항목별 1줄(정상일 때)."""

    BASE_FEE = "BASE_FEE"  # 기본료
    API_CALL = "API_CALL"  # API 호출 건수
    STORAGE = "STORAGE"  # 데이터 저장 용량


class Unit(StrEnum):
    MONTH = "MONTH"
    CALL = "CALL"
    GB = "GB"


CHARGE_ITEM_UNIT: dict[ChargeItem, Unit] = {
    ChargeItem.BASE_FEE: Unit.MONTH,
    ChargeItem.API_CALL: Unit.CALL,
    ChargeItem.STORAGE: Unit.GB,
}

CHARGE_ITEM_LINE_NO: dict[ChargeItem, int] = {
    ChargeItem.BASE_FEE: 1,
    ChargeItem.API_CALL: 2,
    ChargeItem.STORAGE: 3,
}
"""청구 상세의 기본 순번(line_no). 중복 청구 줄은 4번부터 붙는다."""

USAGE_ITEMS: tuple[ChargeItem, ...] = (ChargeItem.API_CALL, ChargeItem.STORAGE)
"""사용량을 집계하는 항목. usage_records.usage_type 허용값과 같다."""


class ContractStatus(StrEnum):
    ACTIVE = "ACTIVE"
    TERMINATED = "TERMINATED"


class StaffRole(StrEnum):
    SYSTEM = "SYSTEM"
    OPERATOR = "OPERATOR"  # 처리자
    APPROVER = "APPROVER"  # 승인자


# ---------------------------------------------------------------------------
# 청구·결제 (invoices, payments) 와 대사 결과
# ---------------------------------------------------------------------------


class InvoiceStatus(StrEnum):
    ISSUED = "ISSUED"  # 발행
    VOID = "VOID"  # 발행 취소 (초기 데이터에는 없음)


class PaymentMethod(StrEnum):
    BANK_TRANSFER = "BANK_TRANSFER"
    CARD = "CARD"
    AUTO_DEBIT = "AUTO_DEBIT"


class PaymentStatus(StrEnum):
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class PaymentState(StrEnum):
    """정산·대사 엔진이 계산하는 청구서별 수납 상태 (설계서 3.7). DB에 저장하지 않는 계산값."""

    PAID = "PAID"  # 완납
    PENDING = "PENDING"  # 납부 대기 (기한 전, 정상)
    UNPAID = "UNPAID"  # 미결제
    SHORT = "SHORT"  # 결제 불일치 - 부족
    OVER = "OVER"  # 결제 불일치 - 초과


# ---------------------------------------------------------------------------
# 이의제기 (disputes)
# ---------------------------------------------------------------------------


class DisputeChannel(StrEnum):
    EMAIL = "EMAIL"
    PHONE = "PHONE"
    PORTAL = "PORTAL"


class DisputeType(StrEnum):
    """고객이 고른 이의제기 유형. 실제 원인과 다를 수 있다."""

    AMOUNT_HIGH = "AMOUNT_HIGH"
    USAGE_DOUBT = "USAGE_DOUBT"
    RATE_DOUBT = "RATE_DOUBT"
    DUPLICATE = "DUPLICATE"
    PAYMENT = "PAYMENT"
    OTHER = "OTHER"


class DisputeStatus(StrEnum):
    RECEIVED = "RECEIVED"
    IN_REVIEW = "IN_REVIEW"
    RESOLVED_CORRECTED = "RESOLVED_CORRECTED"  # 정정 후 종결
    RESOLVED_NO_ERROR = "RESOLVED_NO_ERROR"  # 정상 안내 후 종결


class DisputeConclusion(StrEnum):
    """이의제기 진단의 시스템 결론 (S9). DB에 저장하지 않는 계산값이며 진단 보고서에 남긴다."""

    CORRECTION_REQUIRED = "CORRECTION_REQUIRED"  # 청구 오류 확인 → 정정 필요
    OVERPAYMENT_REFUND = "OVERPAYMENT_REFUND"  # 청구 정상, 초과 수납 → 환불 안내
    PAYMENT_FOLLOW_UP = "PAYMENT_FOLLOW_UP"  # 청구 정상, 미결제·부족 납부 → 수납 안내
    NO_BILLING_ERROR = "NO_BILLING_ERROR"  # 청구 정상 → 계산 근거 안내


# ---------------------------------------------------------------------------
# 탐지 (detection_results) — 분류 체계: 원인 / 수납 / 경고 + 방향
# ---------------------------------------------------------------------------


class RuleCode(StrEnum):
    R01 = "R01"  # 요율 오류
    R02 = "R02"  # 사용량 오류
    R03 = "R03"  # 중복 청구
    R04 = "R04"  # 과소 청구 (할인 과다 적용)
    R05 = "R05"  # 미결제
    R06 = "R06"  # 결제 불일치
    R07 = "R07"  # 비정상 청구 증가 (경고)


class FindingType(StrEnum):
    RATE_MISMATCH = "RATE_MISMATCH"
    USAGE_MISMATCH = "USAGE_MISMATCH"
    DUPLICATE_CHARGE = "DUPLICATE_CHARGE"
    DISCOUNT_MISMATCH = "DISCOUNT_MISMATCH"
    UNPAID = "UNPAID"
    PAYMENT_MISMATCH = "PAYMENT_MISMATCH"
    ABNORMAL_INCREASE = "ABNORMAL_INCREASE"


class Severity(StrEnum):
    ERROR = "ERROR"
    WARNING = "WARNING"


class FindingCategory(StrEnum):
    """오류 분류 체계의 첫 번째 축 (설계서 P7, 4.1)."""

    CAUSE = "CAUSE"  # 청구 금액 오류의 원인 → 청구 정정 대상
    COLLECTION = "COLLECTION"  # 수납 문제 → 청구 정정 대상이 아님
    WARNING = "WARNING"  # 징후 → 원인 확인 필요


class Direction(StrEnum):
    """오류 분류 체계의 두 번째 축: 금액이 많게 청구됐나 적게 청구됐나."""

    OVER = "OVER"  # 과다 청구 (impact_amount > 0)
    UNDER = "UNDER"  # 과소 청구 (impact_amount < 0)


class ReviewStatus(StrEnum):
    OPEN = "OPEN"
    CONFIRMED = "CONFIRMED"  # 오류 확정
    DISMISSED = "DISMISSED"  # 오류 아님


RULE_FINDING: dict[RuleCode, FindingType] = {
    RuleCode.R01: FindingType.RATE_MISMATCH,
    RuleCode.R02: FindingType.USAGE_MISMATCH,
    RuleCode.R03: FindingType.DUPLICATE_CHARGE,
    RuleCode.R04: FindingType.DISCOUNT_MISMATCH,
    RuleCode.R05: FindingType.UNPAID,
    RuleCode.R06: FindingType.PAYMENT_MISMATCH,
    RuleCode.R07: FindingType.ABNORMAL_INCREASE,
}

RULE_CATEGORY: dict[RuleCode, FindingCategory] = {
    RuleCode.R01: FindingCategory.CAUSE,
    RuleCode.R02: FindingCategory.CAUSE,
    RuleCode.R03: FindingCategory.CAUSE,
    RuleCode.R04: FindingCategory.CAUSE,
    RuleCode.R05: FindingCategory.COLLECTION,
    RuleCode.R06: FindingCategory.COLLECTION,
    RuleCode.R07: FindingCategory.WARNING,
}

RULE_SEVERITY: dict[RuleCode, Severity] = {
    rule: (Severity.WARNING if category is FindingCategory.WARNING else Severity.ERROR)
    for rule, category in RULE_CATEGORY.items()
}

CORRECTABLE_RULES: frozenset[RuleCode] = frozenset(
    rule for rule, category in RULE_CATEGORY.items() if category is FindingCategory.CAUSE
)
"""청구 정정(corrections)을 만들 수 있는 규칙. 수납(R05·R06)과 경고(R07)는 제외 (승인 조건 2)."""


def direction_of(impact_amount: int) -> Direction | None:
    """금액 영향의 부호로 과다·과소를 판단한다. 0이면 방향이 없다."""
    if impact_amount > 0:
        return Direction.OVER
    if impact_amount < 0:
        return Direction.UNDER
    return None


# ---------------------------------------------------------------------------
# 정정 (corrections)
# ---------------------------------------------------------------------------


class ReasonCode(StrEnum):
    RATE_ERROR = "RATE_ERROR"
    USAGE_ERROR = "USAGE_ERROR"
    DUPLICATE_CHARGE = "DUPLICATE_CHARGE"
    DISCOUNT_ERROR = "DISCOUNT_ERROR"


RULE_REASON: dict[RuleCode, ReasonCode] = {
    RuleCode.R01: ReasonCode.RATE_ERROR,
    RuleCode.R02: ReasonCode.USAGE_ERROR,
    RuleCode.R03: ReasonCode.DUPLICATE_CHARGE,
    RuleCode.R04: ReasonCode.DISCOUNT_ERROR,
}


class SettlementMethod(StrEnum):
    NEXT_INVOICE_CREDIT = "NEXT_INVOICE_CREDIT"  # 감액: 다음 청구에서 차감
    REFUND = "REFUND"  # 감액: 해지 고객 환불
    ADDITIONAL_CHARGE = "ADDITIONAL_CHARGE"  # 증액: 추가 청구 (새 청구서는 만들지 않음)


class CorrectionStatus(StrEnum):
    REQUESTED = "REQUESTED"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


# ---------------------------------------------------------------------------
# 처리 이력 (status_history) 과 상태 전이 규칙
# ---------------------------------------------------------------------------


class EntityType(StrEnum):
    DISPUTE = "DISPUTE"
    DETECTION = "DETECTION"
    CORRECTION = "CORRECTION"


ALLOWED_TRANSITIONS: dict[EntityType, dict[str | None, frozenset[str]]] = {
    # 키: 현재 상태(None = 새로 생성), 값: 바뀔 수 있는 다음 상태
    EntityType.DISPUTE: {
        None: frozenset({DisputeStatus.RECEIVED}),
        DisputeStatus.RECEIVED: frozenset({DisputeStatus.IN_REVIEW}),
        DisputeStatus.IN_REVIEW: frozenset(
            {DisputeStatus.RESOLVED_CORRECTED, DisputeStatus.RESOLVED_NO_ERROR}
        ),
        DisputeStatus.RESOLVED_CORRECTED: frozenset(),
        DisputeStatus.RESOLVED_NO_ERROR: frozenset(),
    },
    EntityType.DETECTION: {
        None: frozenset({ReviewStatus.OPEN}),
        ReviewStatus.OPEN: frozenset({ReviewStatus.CONFIRMED, ReviewStatus.DISMISSED}),
        ReviewStatus.CONFIRMED: frozenset(),
        ReviewStatus.DISMISSED: frozenset(),
    },
    EntityType.CORRECTION: {
        None: frozenset({CorrectionStatus.REQUESTED}),
        CorrectionStatus.REQUESTED: frozenset({CorrectionStatus.APPROVED, CorrectionStatus.REJECTED}),
        CorrectionStatus.APPROVED: frozenset(),
        CorrectionStatus.REJECTED: frozenset(),
    },
}
"""상태가 바뀔 수 있는 길. 여기에 없는 변경(예: RECEIVED → RESOLVED_NO_ERROR)은 서비스에서 거부한다.
종결 상태는 빈 집합이라 다시 바뀌지 않는다."""


def is_allowed_transition(entity_type: EntityType, from_status: str | None, to_status: str) -> bool:
    return to_status in ALLOWED_TRANSITIONS[entity_type].get(from_status, frozenset())


# ---------------------------------------------------------------------------
# 가상 데이터 시나리오 (Ground Truth 전용 — 탐지 엔진은 쓰지 않는다)
# ---------------------------------------------------------------------------


class ScenarioCode(StrEnum):
    """생성기가 청구서에 붙이는 정답 라벨 (설계서 5.7 gt_invoice_labels.scenario_code)."""

    NORMAL = "NORMAL"
    RATE_ERROR = "RATE_ERROR"
    USAGE_ERROR = "USAGE_ERROR"
    DUPLICATE_CHARGE = "DUPLICATE_CHARGE"
    UNDER_BILLING = "UNDER_BILLING"
    UNPAID = "UNPAID"
    PAYMENT_MISMATCH = "PAYMENT_MISMATCH"
    GENUINE_SPIKE = "GENUINE_SPIKE"


SCENARIO_EXPECTED_RULE: dict[ScenarioCode, RuleCode | None] = {
    ScenarioCode.NORMAL: None,
    ScenarioCode.RATE_ERROR: RuleCode.R01,
    ScenarioCode.USAGE_ERROR: RuleCode.R02,
    ScenarioCode.DUPLICATE_CHARGE: RuleCode.R03,
    ScenarioCode.UNDER_BILLING: RuleCode.R04,
    ScenarioCode.UNPAID: RuleCode.R05,
    ScenarioCode.PAYMENT_MISMATCH: RuleCode.R06,
    ScenarioCode.GENUINE_SPIKE: RuleCode.R07,
}
"""시나리오별로 '탐지되어야 하는 규칙'. 채점(evaluation)에서만 쓴다."""
