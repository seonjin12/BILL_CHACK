"""청구서 근거 화면 조회 (계획서 2.9 ②): 청구값 vs 원천 재계산값, 결제, 탐지 결과·안내 문장, 이의제기·정정."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pandas as pd
import psycopg

from billing_check.detection.data import DetectionData
from billing_check.queries.common import frame

ITEM_ORDER = {"BASE_FEE": 0, "API_CALL": 1, "STORAGE": 2}


@dataclass
class InvoiceEvidence:
    invoice: dict[str, Any]
    contract: dict[str, Any]
    billed_total: int
    recalculated_total: int
    impact: int  # 청구 − 재계산 (양수 = 과다)
    billed_lines: pd.DataFrame  # 청구서에 적힌 줄 (중복 줄 포함)
    recalculated_lines: pd.DataFrame  # 원천 데이터로 다시 계산한 줄 (항목별 1줄)
    item_comparison: pd.DataFrame  # 항목별 청구 금액 합 vs 재계산 금액
    amounts: pd.DataFrame  # 할인 전·할인·공급가액·부가세·합계 비교
    payment_state: dict[str, Any]
    payments: pd.DataFrame
    detections: pd.DataFrame
    disputes: pd.DataFrame
    corrections: pd.DataFrame


def invoice_options(conn: psycopg.Connection, run_id: str | None) -> pd.DataFrame:
    """선택 목록: 탐지 결과가 있는 청구서를 먼저, 나머지는 청구서 번호 순."""
    return frame(conn, """SELECT i.invoice_id, i.contract_id, i.total_amount,
                                 string_agg(DISTINCT d.rule_code, ',' ORDER BY d.rule_code) AS rules
                          FROM invoices i LEFT JOIN detection_results d ON d.invoice_id = i.invoice_id AND d.run_id = %s
                          GROUP BY i.invoice_id ORDER BY (count(d.detection_id) = 0), i.invoice_id""", (run_id,))


def invoice_evidence(conn: psycopg.Connection, data: DetectionData, invoice_id: str, run_id: str | None) -> InvoiceEvidence:
    view = data.views[invoice_id]
    billed = pd.DataFrame([{
        "line_no": int(r["line_no"]), "charge_item": r["charge_item"], "rate_id": r["rate_id"],
        "qty": int(r["billed_qty"]), "included_qty": int(r["applied_included_qty"]),
        "billable_qty": int(r["billable_qty"]), "unit_price": int(r["applied_unit_price"]),
        "line_amount": int(r["line_amount"])} for r in view.lines])
    recalculated = pd.DataFrame([{
        "charge_item": line.charge_item.value, "rate_id": line.rate_id, "qty": line.qty,
        "included_qty": line.included_qty, "billable_qty": line.billable_qty, "unit_price": line.unit_price,
        "line_amount": line.line_amount} for line in view.priced.lines])
    billed_sum = billed.groupby("charge_item")["line_amount"].agg(["sum", "count"])
    comparison = []
    for item in sorted(set(billed["charge_item"]) | set(recalculated["charge_item"]), key=ITEM_ORDER.get):
        b = int(billed_sum.loc[item, "sum"]) if item in billed_sum.index else 0
        n = int(billed_sum.loc[item, "count"]) if item in billed_sum.index else 0
        r = recalculated.loc[recalculated["charge_item"] == item, "line_amount"]
        rv = int(r.iloc[0]) if len(r) else 0
        comparison.append({"charge_item": item, "billed_lines": n, "billed_amount": b, "recalculated_amount": rv,
                           "difference": b - rv})
    inv, a = view.invoice, view.priced.amount
    amounts = pd.DataFrame([
        {"name": key, "billed": int(inv[col]), "recalculated": int(getattr(a, attr)),
         "difference": int(inv[col]) - int(getattr(a, attr))}
        for key, col, attr in (("subtotal", "subtotal_amount", "subtotal_amount"),
                               ("discount_pct", "applied_discount_pct", "discount_pct"),
                               ("discount", "discount_amount", "discount_amount"),
                               ("supply", "supply_amount", "supply_amount"), ("vat", "vat_amount", "vat_amount"),
                               ("total", "total_amount", "total_amount"))])
    payments = pd.DataFrame(list(data.payments_by_invoice.get(invoice_id, ())),
                            columns=["payment_id", "payment_date", "payment_amount", "payment_method", "payment_status"])
    detections = frame(conn, """SELECT detection_id, rule_code, severity, line_id, impact_amount, review_status,
                                       evidence->>'explanation' AS explanation
                                FROM detection_results WHERE invoice_id = %s AND run_id = %s ORDER BY rule_code, detection_id""",
                       (invoice_id, run_id))
    disputes = frame(conn, """SELECT dispute_id, received_at, dispute_type, dispute_status, assigned_staff_id
                              FROM disputes WHERE invoice_id = %s ORDER BY dispute_id""", (invoice_id,))
    corrections = frame(conn, """SELECT correction_id, correction_status, correction_amount, settlement_method,
                                        before_total_amount, after_total_amount, requested_by, approved_by
                                 FROM corrections WHERE invoice_id = %s ORDER BY correction_id""", (invoice_id,))
    return InvoiceEvidence(
        invoice=dict(inv), contract=dict(view.contract), billed_total=view.billed_total,
        recalculated_total=view.recalculated_total, impact=view.impact, billed_lines=billed,
        recalculated_lines=recalculated, item_comparison=pd.DataFrame(comparison), amounts=amounts,
        payment_state=dict(data.reconciliation[invoice_id]), payments=payments, detections=detections,
        disputes=disputes, corrections=corrections)
