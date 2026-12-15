"""탐지 규칙 테스트용 '작은 세계' — 손 예시로 계약·사용량·청구서·청구 상세 표를 만든다.

청구 상세를 따로 주지 않으면 원천 데이터로 정상 청구를 만든다. 표는 실제 적재와 같은 타입으로 바꿔 준다.
"""

from __future__ import annotations

from datetime import date

import pandas as pd

from billing_check.billing.calculator import price_invoice, price_line, reprice_from_source
from billing_check.billing.rates import BillingPeriod, Rate
from billing_check.codes import ChargeItem, PlanId
from billing_check.validation.loading import TABLE_SCHEMAS, parse_text_table

TABLES = ("contracts", "plan_rates", "usage_records", "invoices", "invoice_lines", "payments")


def _s(v) -> str:
    return "" if v is None else str(v)


class World:
    def __init__(self, rate_card: list[dict]):
        self.rate_card = rate_card
        self.rates = [Rate.from_record(r) for r in rate_card]
        self.rows: dict[str, list[dict]] = {t: [] for t in TABLES}
        self.rows["plan_rates"] = [dict(r) for r in rate_card]
        self._n = 0

    def _rate_id(self, plan: str, item: str, price: int) -> str:
        return next(r["rate_id"] for r in self.rate_card
                    if r["plan_id"] == plan and r["charge_item"] == item and r["unit_price"] == price)

    def add_invoice(self, plan: str, discount_pct: int, usage_month: str, usage: dict[str, int], *,
                    billed_lines: list[dict] | None = None, billed_discount_pct: int | None = None,
                    contract_id: str | None = None) -> str:
        """청구서 1건(과 계약·원천 사용량)을 넣고 invoice_id를 돌려준다."""
        self._n += 1
        n = self._n
        period = BillingPeriod.of_month(usage_month)
        cid = contract_id or f"CT{n:05d}"
        if not any(c["contract_id"] == cid for c in self.rows["contracts"]):
            self.rows["contracts"].append({
                "contract_id": cid, "customer_id": f"C{n:04d}", "plan_id": plan, "contract_start_date": "2024-01-01",
                "contract_end_date": None, "contract_status": "ACTIVE", "discount_pct": discount_pct, "contract_note": None})
        for item, qty in usage.items():
            self.rows["usage_records"].append({
                "usage_id": f"U{len(self.rows['usage_records']) + 1:06d}", "contract_id": cid, "usage_type": item,
                "usage_period_start": period.start, "usage_period_end": period.end, "quantity": qty,
                "collected_at": f"{period.end.isoformat()} 23:59:00"})

        if billed_lines is None:
            priced = reprice_from_source(PlanId(plan), discount_pct, {ChargeItem(k): v for k, v in usage.items()},
                                         self.rates, period)
            lines = list(priced.lines)
        else:
            lines = [price_line(ChargeItem(b["charge_item"]), b["qty"], b["included_qty"], b["unit_price"],
                                rate_id=b.get("rate_id") or self._rate_id(plan, b["charge_item"], b["unit_price"]))
                     for b in billed_lines]
        disc = discount_pct if billed_discount_pct is None else billed_discount_pct
        amount = price_invoice(lines, disc)

        iid = f"INV-{period.start:%Y%m}-{n:05d}"
        nxt = date(period.end.year + (period.end.month == 12), period.end.month % 12 + 1, 1)
        self.rows["invoices"].append({
            "invoice_id": iid, "contract_id": cid, "billing_period_start": period.start, "billing_period_end": period.end,
            "invoice_date": nxt.replace(day=5), "due_date": nxt.replace(day=25),
            "base_fee_amount": amount.base_fee_amount, "usage_fee_amount": amount.usage_fee_amount,
            "subtotal_amount": amount.subtotal_amount, "applied_discount_pct": disc,
            "discount_amount": amount.discount_amount, "supply_amount": amount.supply_amount,
            "vat_amount": amount.vat_amount, "total_amount": amount.total_amount, "invoice_status": "ISSUED",
            "issued_at": f"{nxt.replace(day=5).isoformat()} 09:00:00"})
        for no, line in enumerate(lines, start=1):
            self.rows["invoice_lines"].append({
                "line_id": f"IL{len(self.rows['invoice_lines']) + 1:07d}", "invoice_id": iid, "line_no": no,
                "charge_item": line.charge_item.value, "rate_id": line.rate_id, "billed_qty": line.qty,
                "applied_included_qty": line.included_qty, "billable_qty": line.billable_qty,
                "applied_unit_price": line.unit_price, "line_amount": line.line_amount})
        return iid

    def add_payment(self, invoice_id: str, payment_date: str, amount: int, *, method: str = "CARD",
                    status: str = "SUCCESS") -> None:
        self.rows["payments"].append({
            "payment_id": f"PAY{len(self.rows['payments']) + 1:07d}", "invoice_id": invoice_id,
            "payment_date": payment_date, "payment_amount": amount, "payment_method": method, "payment_status": status})

    def total_of(self, invoice_id: str) -> int:
        return next(r["total_amount"] for r in self.rows["invoices"] if r["invoice_id"] == invoice_id)

    def lines_of(self, invoice_id: str) -> list[dict]:
        return [r for r in self.rows["invoice_lines"] if r["invoice_id"] == invoice_id]

    def tables(self) -> dict[str, pd.DataFrame]:
        out = {}
        for name in TABLES:
            cols = [c for c, _ in TABLE_SCHEMAS[name]]
            text = pd.DataFrame([{c: _s(r.get(c)) for c in cols} for r in self.rows[name]], columns=cols, dtype=str)
            out[name], violations = parse_text_table(name, text)
            assert not violations, violations
        return out
