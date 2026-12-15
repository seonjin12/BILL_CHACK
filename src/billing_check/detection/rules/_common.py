"""규칙들이 근거(evidence)를 만들 때 함께 쓰는 작은 도구."""

from __future__ import annotations

from datetime import date, datetime

from billing_check.billing.rates import Rate


def iso(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def rate_info(rate: Rate | None) -> dict | None:
    if rate is None:
        return None
    return {"rate_id": rate.rate_id, "unit_price": rate.unit_price, "included_qty": rate.included_qty,
            "effective_from": iso(rate.effective_from), "effective_to": iso(rate.effective_to)}


def payment_info(p: dict) -> dict:
    return {"payment_id": p["payment_id"], "payment_date": iso(p["payment_date"]), "payment_method": p["payment_method"],
            "payment_amount": int(p["payment_amount"]), "payment_status": p["payment_status"]}
