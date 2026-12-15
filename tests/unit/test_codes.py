"""codes.py가 데이터 설계서 v1.0의 허용값·분류 체계와 같은지 확인한다."""

from billing_check import codes
from billing_check.codes import (
    ALLOWED_TRANSITIONS,
    CORRECTABLE_RULES,
    RULE_CATEGORY,
    RULE_FINDING,
    RULE_REASON,
    RULE_SEVERITY,
    SCENARIO_EXPECTED_RULE,
    ChargeItem,
    CorrectionStatus,
    Direction,
    DisputeStatus,
    EntityType,
    FindingCategory,
    ReviewStatus,
    RuleCode,
    ScenarioCode,
    Severity,
    direction_of,
    is_allowed_transition,
)


def test_business_constants_match_design():
    # 설계서 3.1, 3.5, 4.8, 3.7
    assert codes.VAT_PCT == 10
    assert codes.ALLOWED_DISCOUNT_PCTS == (0, 5, 10, 15)
    assert codes.SPIKE_RATIO_PCT == 150
    assert codes.SPIKE_MIN_INCREASE_KRW == 50_000
    assert codes.PAYMENT_TOLERANCE_KRW == 0


def test_enum_values_equal_their_names():
    # CSV·DB에 저장되는 문자열이 상수 이름과 같아야 헷갈리지 않는다
    for enum_cls in [obj for obj in vars(codes).values() if isinstance(obj, type) and issubclass(obj, str)]:
        if enum_cls is str:
            continue
        for member in enum_cls:
            assert member.value == member.name, f"{enum_cls.__name__}.{member.name}"


def test_every_charge_item_has_unit_and_line_no():
    assert set(codes.CHARGE_ITEM_UNIT) == set(ChargeItem)
    assert sorted(codes.CHARGE_ITEM_LINE_NO.values()) == [1, 2, 3]
    assert ChargeItem.BASE_FEE not in codes.USAGE_ITEMS


def test_every_rule_is_classified():
    # 승인 조건 1: 모든 규칙이 원인/수납/경고 중 하나로 분류된다
    for mapping in (RULE_FINDING, RULE_CATEGORY, RULE_SEVERITY):
        assert set(mapping) == set(RuleCode)


def test_classification_matches_design_4_1():
    cause = {RuleCode.R01, RuleCode.R02, RuleCode.R03, RuleCode.R04}
    collection = {RuleCode.R05, RuleCode.R06}
    assert {r for r, c in RULE_CATEGORY.items() if c is FindingCategory.CAUSE} == cause
    assert {r for r, c in RULE_CATEGORY.items() if c is FindingCategory.COLLECTION} == collection
    assert RULE_CATEGORY[RuleCode.R07] is FindingCategory.WARNING
    assert RULE_SEVERITY[RuleCode.R07] is Severity.WARNING
    assert all(RULE_SEVERITY[r] is Severity.ERROR for r in cause | collection)


def test_only_cause_rules_can_be_corrected():
    # 승인 조건 2: 미결제·결제 불일치는 청구 정정 대상이 아니다
    assert CORRECTABLE_RULES == {RuleCode.R01, RuleCode.R02, RuleCode.R03, RuleCode.R04}
    assert set(RULE_REASON) == CORRECTABLE_RULES


def test_direction_from_impact_amount():
    # 금액 영향 = 청구액 − 정상액. 양수면 과다, 음수면 과소
    assert direction_of(131_027) is Direction.OVER
    assert direction_of(-53_790) is Direction.UNDER
    assert direction_of(0) is None


def test_every_scenario_has_expected_rule():
    assert set(SCENARIO_EXPECTED_RULE) == set(ScenarioCode)
    assert SCENARIO_EXPECTED_RULE[ScenarioCode.NORMAL] is None
    # 정상 외 시나리오는 서로 다른 규칙 하나씩에 대응한다
    rules = [r for s, r in SCENARIO_EXPECTED_RULE.items() if s is not ScenarioCode.NORMAL]
    assert sorted(rules) == sorted(RuleCode)


class TestTransitions:
    def test_dispute_flow(self):
        t = EntityType.DISPUTE
        assert is_allowed_transition(t, None, DisputeStatus.RECEIVED)
        assert is_allowed_transition(t, DisputeStatus.RECEIVED, DisputeStatus.IN_REVIEW)
        assert is_allowed_transition(t, DisputeStatus.IN_REVIEW, DisputeStatus.RESOLVED_CORRECTED)
        assert is_allowed_transition(t, DisputeStatus.IN_REVIEW, DisputeStatus.RESOLVED_NO_ERROR)

    def test_dispute_cannot_skip_review_or_reopen(self):
        t = EntityType.DISPUTE
        assert not is_allowed_transition(t, DisputeStatus.RECEIVED, DisputeStatus.RESOLVED_NO_ERROR)
        assert not is_allowed_transition(t, DisputeStatus.RESOLVED_CORRECTED, DisputeStatus.IN_REVIEW)
        assert not is_allowed_transition(t, None, DisputeStatus.IN_REVIEW)

    def test_correction_flow(self):
        t = EntityType.CORRECTION
        assert is_allowed_transition(t, None, CorrectionStatus.REQUESTED)
        assert is_allowed_transition(t, CorrectionStatus.REQUESTED, CorrectionStatus.APPROVED)
        assert is_allowed_transition(t, CorrectionStatus.REQUESTED, CorrectionStatus.REJECTED)
        assert not is_allowed_transition(t, CorrectionStatus.APPROVED, CorrectionStatus.REJECTED)
        assert not is_allowed_transition(t, CorrectionStatus.REJECTED, CorrectionStatus.APPROVED)

    def test_detection_review_flow(self):
        t = EntityType.DETECTION
        assert is_allowed_transition(t, ReviewStatus.OPEN, ReviewStatus.CONFIRMED)
        assert not is_allowed_transition(t, ReviewStatus.DISMISSED, ReviewStatus.CONFIRMED)

    def test_every_status_is_in_transition_table(self):
        # 상태 코드를 추가하고 전이표에 빠뜨리는 실수를 막는다
        for entity, status_enum in (
            (EntityType.DISPUTE, DisputeStatus),
            (EntityType.DETECTION, ReviewStatus),
            (EntityType.CORRECTION, CorrectionStatus),
        ):
            table = ALLOWED_TRANSITIONS[entity]
            assert set(table) - {None} == set(status_enum)
            for targets in table.values():
                assert targets <= set(status_enum)
