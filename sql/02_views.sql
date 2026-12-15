-- BILLING CHECK 조회용 뷰 (S5)
-- 청구서 + 계약 + 고객 + 요금제 정보와 성공 결제 합계를 한 줄로 보여 준다.
-- 수납 상태 판정(완납·미결제 등)은 넣지 않는다 — 대사 엔진(S6)과 SQL 교차 검증(P1)의 일이다.

CREATE VIEW v_invoice_overview AS
SELECT
    i.invoice_id,
    i.billing_period_start,
    i.invoice_date,
    i.due_date,
    c.contract_id,
    cu.customer_id,
    cu.customer_name,
    cu.customer_type,
    p.plan_id,
    p.plan_name,
    c.discount_pct          AS contract_discount_pct,
    i.applied_discount_pct,
    i.supply_amount,
    i.vat_amount,
    i.total_amount,
    COALESCE(paid.success_amount, 0) AS success_paid_amount,
    COALESCE(paid.payment_count, 0)  AS payment_count
FROM invoices i
JOIN contracts c  ON c.contract_id = i.contract_id
JOIN customers cu ON cu.customer_id = c.customer_id
JOIN plans p      ON p.plan_id = c.plan_id
LEFT JOIN (
    SELECT invoice_id,
           SUM(payment_amount) FILTER (WHERE payment_status = 'SUCCESS') AS success_amount,
           COUNT(*)                                                     AS payment_count
    FROM payments
    GROUP BY invoice_id
) paid ON paid.invoice_id = i.invoice_id;
