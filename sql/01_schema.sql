-- BILLING CHECK 앱 DB 스키마 (S5) — 데이터 설계서 STEP 1·2 기준, 13개 표
--
-- 원칙 (review_log S5 결정 B1)
-- 1. PK·FK·형식·산식 규칙은 DB가 강제한다.
-- 2. 일부러 넣은 오류 시나리오는 막지 않는다. 그것을 찾는 것은 탐지 엔진(S7)의 일이다.
--    - invoice_lines에 (invoice_id, charge_item) 고유 제약 없음   → 중복 청구(R03) 재현 (설계서 P8)
--    - invoices.applied_discount_pct는 0~100 범위만             → 과소 청구(R04)의 20% 할인 허용
--    - 적용 요율이 청구 기간에 맞는지, 청구 사용량 = 원천 사용량인지는 검사하지 않음 → 요율·사용량 오류(R01·R02)
-- 3. 정답(Ground Truth) 표는 이 DB에 만들지 않는다 (승인 조건 4).
-- 4. 금액은 원 단위 정수(BIGINT). 일시는 시간대 없는 TIMESTAMP이며 모두 한국 표준시(KST) 기준이다.

CREATE EXTENSION IF NOT EXISTS btree_gist;  -- 요율 기간 겹침 금지 배타 제약용 (결정 B5)

-- ---------------------------------------------------------------- 기준 정보

CREATE TABLE customers (
    customer_id      VARCHAR(10)  PRIMARY KEY,
    customer_name    VARCHAR(100) NOT NULL CHECK (customer_name <> ''),
    customer_type    VARCHAR(20)  NOT NULL CHECK (customer_type IN ('ENTERPRISE', 'SMB', 'STARTUP')),
    signup_date      DATE         NOT NULL,
    customer_status  VARCHAR(20)  NOT NULL CHECK (customer_status IN ('ACTIVE', 'CHURNED'))
);

CREATE TABLE plans (
    plan_id          VARCHAR(20)  PRIMARY KEY,
    plan_name        VARCHAR(50)  NOT NULL,
    plan_description VARCHAR(200)
);

CREATE TABLE plan_rates (
    rate_id          VARCHAR(10)  PRIMARY KEY,
    plan_id          VARCHAR(20)  NOT NULL REFERENCES plans (plan_id),
    charge_item      VARCHAR(20)  NOT NULL CHECK (charge_item IN ('BASE_FEE', 'API_CALL', 'STORAGE')),
    unit             VARCHAR(10)  NOT NULL CHECK (unit IN ('MONTH', 'CALL', 'GB')),
    unit_price       BIGINT       NOT NULL CHECK (unit_price >= 0),
    included_qty     BIGINT       NOT NULL CHECK (included_qty >= 0),
    effective_from   DATE         NOT NULL CHECK (EXTRACT(DAY FROM effective_from) = 1),
    effective_to     DATE         CHECK (effective_to IS NULL OR (effective_to >= effective_from AND EXTRACT(DAY FROM effective_to + 1) = 1)),
    -- 같은 요금제·항목의 적용 기간은 겹칠 수 없다 (종료일 NULL = 계속 적용)
    CONSTRAINT plan_rates_no_overlap EXCLUDE USING gist (
        plan_id WITH =, charge_item WITH =, daterange(effective_from, effective_to, '[]') WITH &&
    )
);

CREATE TABLE staff (
    staff_id         VARCHAR(10)  PRIMARY KEY,
    staff_name       VARCHAR(50)  NOT NULL,
    role             VARCHAR(20)  NOT NULL CHECK (role IN ('SYSTEM', 'OPERATOR', 'APPROVER'))
);

CREATE TABLE contracts (
    contract_id          VARCHAR(10)  PRIMARY KEY,
    customer_id          VARCHAR(10)  NOT NULL REFERENCES customers (customer_id),
    plan_id              VARCHAR(20)  NOT NULL REFERENCES plans (plan_id),
    contract_start_date  DATE         NOT NULL CHECK (EXTRACT(DAY FROM contract_start_date) = 1),
    contract_end_date    DATE         CHECK (contract_end_date IS NULL OR (contract_end_date >= contract_start_date AND EXTRACT(DAY FROM contract_end_date + 1) = 1)),
    contract_status      VARCHAR(20)  NOT NULL CHECK (contract_status IN ('ACTIVE', 'TERMINATED')),
    discount_pct         SMALLINT     NOT NULL CHECK (discount_pct IN (0, 5, 10, 15)),  -- 계약 할인율 허용값
    contract_note        VARCHAR(200)
);

-- ---------------------------------------------------------------- 원천 사용량

CREATE TABLE usage_records (
    usage_id             VARCHAR(12)  PRIMARY KEY,
    contract_id          VARCHAR(10)  NOT NULL REFERENCES contracts (contract_id),
    usage_type           VARCHAR(20)  NOT NULL CHECK (usage_type IN ('API_CALL', 'STORAGE')),
    usage_period_start   DATE         NOT NULL CHECK (EXTRACT(DAY FROM usage_period_start) = 1),
    usage_period_end     DATE         NOT NULL,
    quantity             BIGINT       NOT NULL CHECK (quantity >= 0),
    collected_at         TIMESTAMP    NOT NULL,
    CONSTRAINT usage_period_is_whole_month CHECK (usage_period_end = (usage_period_start + INTERVAL '1 month - 1 day')::date),
    CONSTRAINT usage_one_row_per_contract_type_month UNIQUE (contract_id, usage_type, usage_period_start)
);

-- ---------------------------------------------------------------- 청구 (원본, 수정 금지)

CREATE TABLE invoices (
    invoice_id             VARCHAR(20)  PRIMARY KEY,
    contract_id            VARCHAR(10)  NOT NULL REFERENCES contracts (contract_id),
    billing_period_start   DATE         NOT NULL CHECK (EXTRACT(DAY FROM billing_period_start) = 1),
    billing_period_end     DATE         NOT NULL,
    invoice_date           DATE         NOT NULL,
    due_date               DATE         NOT NULL,
    base_fee_amount        BIGINT       NOT NULL CHECK (base_fee_amount >= 0),
    usage_fee_amount       BIGINT       NOT NULL CHECK (usage_fee_amount >= 0),
    subtotal_amount        BIGINT       NOT NULL CHECK (subtotal_amount >= 0),
    applied_discount_pct   SMALLINT     NOT NULL CHECK (applied_discount_pct BETWEEN 0 AND 100),  -- 허용값 목록이 아닌 범위 (R04)
    discount_amount        BIGINT       NOT NULL CHECK (discount_amount >= 0),
    supply_amount          BIGINT       NOT NULL CHECK (supply_amount >= 0),
    vat_amount             BIGINT       NOT NULL CHECK (vat_amount >= 0),
    total_amount           BIGINT       NOT NULL CHECK (total_amount >= 0),
    invoice_status         VARCHAR(20)  NOT NULL CHECK (invoice_status IN ('ISSUED', 'VOID')),
    issued_at              TIMESTAMP    NOT NULL,
    CONSTRAINT invoice_period_is_whole_month CHECK (billing_period_end = (billing_period_start + INTERVAL '1 month - 1 day')::date),
    CONSTRAINT invoice_date_before_due CHECK (invoice_date < due_date),
    -- 헤더 산식 (설계서 3.2): 원 미만 버림. 금액이 0 이상이라 정수 나눗셈 = 버림
    CONSTRAINT invoice_subtotal CHECK (subtotal_amount = base_fee_amount + usage_fee_amount),
    CONSTRAINT invoice_discount CHECK (discount_amount = subtotal_amount * applied_discount_pct / 100),
    CONSTRAINT invoice_supply   CHECK (supply_amount = subtotal_amount - discount_amount),
    CONSTRAINT invoice_vat      CHECK (vat_amount = supply_amount * 10 / 100),
    CONSTRAINT invoice_total    CHECK (total_amount = supply_amount + vat_amount),
    CONSTRAINT invoice_one_per_contract_month UNIQUE (contract_id, billing_period_start)
);

CREATE TABLE invoice_lines (
    line_id                VARCHAR(12)  PRIMARY KEY,
    invoice_id             VARCHAR(20)  NOT NULL REFERENCES invoices (invoice_id),
    line_no                SMALLINT     NOT NULL CHECK (line_no >= 1),
    charge_item            VARCHAR(20)  NOT NULL CHECK (charge_item IN ('BASE_FEE', 'API_CALL', 'STORAGE')),
    rate_id                VARCHAR(10)  NOT NULL REFERENCES plan_rates (rate_id),  -- 존재만 확인 (기간 적합성은 탐지 R01)
    billed_qty             BIGINT       NOT NULL CHECK (billed_qty >= 0),
    applied_included_qty   BIGINT       NOT NULL CHECK (applied_included_qty >= 0),
    billable_qty           BIGINT       NOT NULL,
    applied_unit_price     BIGINT       NOT NULL CHECK (applied_unit_price >= 0),
    line_amount            BIGINT       NOT NULL,
    CONSTRAINT line_billable_qty CHECK (billable_qty = GREATEST(billed_qty - applied_included_qty, 0)),
    CONSTRAINT line_amount_formula CHECK (line_amount = billable_qty * applied_unit_price),
    CONSTRAINT line_no_unique_in_invoice UNIQUE (invoice_id, line_no)
    -- (invoice_id, charge_item) 고유 제약은 일부러 두지 않는다 — 중복 청구(R03) 재현 (설계서 P8)
);

CREATE TABLE payments (
    payment_id       VARCHAR(12)  PRIMARY KEY,
    invoice_id       VARCHAR(20)  NOT NULL REFERENCES invoices (invoice_id),
    payment_date     DATE         NOT NULL,
    payment_amount   BIGINT       NOT NULL CHECK (payment_amount > 0),
    payment_method   VARCHAR(20)  NOT NULL CHECK (payment_method IN ('BANK_TRANSFER', 'CARD', 'AUTO_DEBIT')),
    payment_status   VARCHAR(20)  NOT NULL CHECK (payment_status IN ('SUCCESS', 'FAILED', 'CANCELLED'))
);

-- ---------------------------------------------------------------- 처리 (앱이 쓰는 표)

CREATE TABLE disputes (
    dispute_id          VARCHAR(10)  PRIMARY KEY,
    invoice_id          VARCHAR(20)  NOT NULL REFERENCES invoices (invoice_id),
    received_at         TIMESTAMP    NOT NULL,
    channel             VARCHAR(20)  NOT NULL CHECK (channel IN ('EMAIL', 'PHONE', 'PORTAL')),
    dispute_type        VARCHAR(20)  NOT NULL CHECK (dispute_type IN ('AMOUNT_HIGH', 'USAGE_DOUBT', 'RATE_DOUBT', 'DUPLICATE', 'PAYMENT', 'OTHER')),
    customer_request    TEXT         NOT NULL CHECK (length(customer_request) BETWEEN 1 AND 1000),
    dispute_status      VARCHAR(20)  NOT NULL CHECK (dispute_status IN ('RECEIVED', 'IN_REVIEW', 'RESOLVED_CORRECTED', 'RESOLVED_NO_ERROR')),
    assigned_staff_id   VARCHAR(10)  REFERENCES staff (staff_id),
    resolved_at         TIMESTAMP    CHECK (resolved_at IS NULL OR resolved_at >= received_at),
    resolution_summary  TEXT
);

CREATE TABLE detection_results (
    detection_id     VARCHAR(12)  PRIMARY KEY,
    run_id           VARCHAR(20)  NOT NULL,
    rule_code        VARCHAR(10)  NOT NULL CHECK (rule_code IN ('R01', 'R02', 'R03', 'R04', 'R05', 'R06', 'R07')),
    invoice_id       VARCHAR(20)  NOT NULL REFERENCES invoices (invoice_id),
    line_id          VARCHAR(12)  REFERENCES invoice_lines (line_id),
    finding_type     VARCHAR(30)  NOT NULL CHECK (finding_type IN ('RATE_MISMATCH', 'USAGE_MISMATCH', 'DUPLICATE_CHARGE', 'DISCOUNT_MISMATCH', 'UNPAID', 'PAYMENT_MISMATCH', 'ABNORMAL_INCREASE')),
    severity         VARCHAR(10)  NOT NULL CHECK (severity IN ('ERROR', 'WARNING')),
    expected_value   VARCHAR(50),
    actual_value     VARCHAR(50),
    impact_amount    BIGINT       NOT NULL,
    evidence         JSONB        NOT NULL,
    detected_at      TIMESTAMP    NOT NULL,
    review_status    VARCHAR(20)  NOT NULL CHECK (review_status IN ('OPEN', 'CONFIRMED', 'DISMISSED'))
);

CREATE TABLE corrections (
    correction_id         VARCHAR(10)  PRIMARY KEY,
    invoice_id            VARCHAR(20)  NOT NULL REFERENCES invoices (invoice_id),
    dispute_id            VARCHAR(10)  REFERENCES disputes (dispute_id),          -- 이의제기 없는 정정 가능
    detection_id          VARCHAR(12)  NOT NULL REFERENCES detection_results (detection_id),
    before_supply_amount  BIGINT       NOT NULL,
    before_vat_amount     BIGINT       NOT NULL,
    before_total_amount   BIGINT       NOT NULL,
    after_supply_amount   BIGINT       NOT NULL,
    after_vat_amount      BIGINT       NOT NULL,
    after_total_amount    BIGINT       NOT NULL,
    correction_amount     BIGINT       NOT NULL CHECK (correction_amount <> 0),
    reason_code           VARCHAR(30)  NOT NULL CHECK (reason_code IN ('RATE_ERROR', 'USAGE_ERROR', 'DUPLICATE_CHARGE', 'DISCOUNT_ERROR')),
    reason_detail         TEXT         NOT NULL,
    settlement_method     VARCHAR(20)  NOT NULL CHECK (settlement_method IN ('NEXT_INVOICE_CREDIT', 'REFUND', 'ADDITIONAL_CHARGE')),
    correction_status     VARCHAR(20)  NOT NULL CHECK (correction_status IN ('REQUESTED', 'APPROVED', 'REJECTED')),
    requested_by          VARCHAR(10)  NOT NULL REFERENCES staff (staff_id),
    requested_at          TIMESTAMP    NOT NULL,
    approved_by           VARCHAR(10)  REFERENCES staff (staff_id),
    processed_at          TIMESTAMP,
    CONSTRAINT correction_amount_formula CHECK (correction_amount = after_total_amount - before_total_amount),  -- 음수 = 감액
    CONSTRAINT correction_approver_not_requester CHECK (approved_by IS NULL OR approved_by <> requested_by)
);
-- 한 청구서에 '요청' 상태 정정은 동시에 1건만 (설계서 STEP 2 ⑫)
CREATE UNIQUE INDEX corrections_one_requested_per_invoice ON corrections (invoice_id) WHERE correction_status = 'REQUESTED';

CREATE TABLE status_history (
    history_id    VARCHAR(12)  PRIMARY KEY,
    entity_type   VARCHAR(20)  NOT NULL CHECK (entity_type IN ('DISPUTE', 'DETECTION', 'CORRECTION')),
    entity_id     VARCHAR(20)  NOT NULL,  -- 세 표 중 하나를 가리켜 FK 불가 → 무결성 검사 T05
    from_status   VARCHAR(20)  CHECK (from_status IS NULL OR from_status IN (
                      'RECEIVED', 'IN_REVIEW', 'RESOLVED_CORRECTED', 'RESOLVED_NO_ERROR',
                      'OPEN', 'CONFIRMED', 'DISMISSED', 'REQUESTED', 'APPROVED', 'REJECTED')),
    to_status     VARCHAR(20)  NOT NULL CHECK (to_status IN (
                      'RECEIVED', 'IN_REVIEW', 'RESOLVED_CORRECTED', 'RESOLVED_NO_ERROR',
                      'OPEN', 'CONFIRMED', 'DISMISSED', 'REQUESTED', 'APPROVED', 'REJECTED')),
    changed_by    VARCHAR(10)  NOT NULL REFERENCES staff (staff_id),
    changed_at    TIMESTAMP    NOT NULL,
    note          TEXT
);

-- ---------------------------------------------------------------- 설명 (시간대)

COMMENT ON SCHEMA public IS 'BILLING CHECK 앱 DB. 모든 TIMESTAMP는 시간대 없이 한국 표준시(KST) 기준. 정답 데이터는 이 DB에 없다.';
COMMENT ON COLUMN invoices.issued_at IS 'KST';
COMMENT ON COLUMN usage_records.collected_at IS 'KST';
COMMENT ON COLUMN disputes.received_at IS 'KST';
COMMENT ON COLUMN status_history.changed_at IS 'KST';
