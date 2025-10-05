from __future__ import annotations

from dataclasses import dataclass
from typing import List, Dict, Any, Optional

@dataclass
class Lot:
    qty: float
    cost_per_share: float

def _round(x: float) -> float:
    # keep more precision internally, round only for output display later
    return float(x)

def derive_fifo_state(initial_lot: Dict[str, Any] | None, transactions: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Returns a dict with:
      remaining_qty, avg_cost, cost_basis_remaining, realized_pl_total, dividend_income_total, open_lots
    """
    open_lots: List[Lot] = []
    realized_pl = 0.0
    dividend_income = 0.0

    if initial_lot:
        qty = float(initial_lot.get("qty", 0.0))
        price = float(initial_lot.get("price", 0.0))
        fees = float(initial_lot.get("fees", 0.0))
        cps = price + (fees / qty if qty else 0.0)
        open_lots.append(Lot(qty=qty, cost_per_share=cps))

    # sort by date string ascending (ISO date/datetime sorts lexicographically)
    txs = sorted(transactions or [], key=lambda t: t.get("date",""))

    for t in txs:
        ttype = (t.get("type") or "").upper()
        if ttype == "BUY":
            qty = float(t.get("qty") or 0.0)
            price = float(t.get("price") or 0.0)
            fees = float(t.get("fees") or 0.0)
            cps = price + (fees / qty if qty else 0.0)
            open_lots.append(Lot(qty=qty, cost_per_share=cps))

        elif ttype == "REINVEST":
            gross = float(t.get("gross") or 0.0)
            price = float(t.get("price") or 0.0)
            fees = float(t.get("fees") or 0.0)
            # qty = (gross - fees) / price ; protect division zero
            qty = (gross - fees) / price if price else 0.0
            cps = price  # fees already deducted via qty-formula
            if qty > 0:
                open_lots.append(Lot(qty=qty, cost_per_share=cps))

        elif ttype == "DIVIDEND":
            amount = float(t.get("gross") or 0.0) - float(t.get("fees") or 0.0)
            dividend_income += amount

        elif ttype == "FEE":
            # simple approach: increase cost basis across open lots proportionally
            total_qty = sum(l.qty for l in open_lots)
            fee = float(t.get("fees") or 0.0)
            if fee and total_qty > 0:
                per_share = fee / total_qty
                for l in open_lots:
                    l.cost_per_share += per_share

        elif ttype == "SELL":
            qty_to_sell = float(t.get("qty") or 0.0)
            sell_price = float(t.get("price") or 0.0)
            fees = float(t.get("fees") or 0.0)

            remaining = qty_to_sell
            total_proceeds = qty_to_sell * sell_price - fees
            total_cost = 0.0

            while remaining > 1e-12 and open_lots:
                l = open_lots[0]
                use = min(l.qty, remaining)
                total_cost += use * l.cost_per_share
                l.qty -= use
                remaining -= use
                if l.qty <= 1e-12:
                    open_lots.pop(0)

            # If sell more than open lots, remaining ignored (no short)
            realized_pl += (total_proceeds - total_cost)

        elif ttype == "SPLIT":
            num = float(t.get("qty") or 0.0)  # reuse qty as numerator
            den = float(t.get("price") or 0.0)  # reuse price as denominator
            if num > 0 and den > 0:
                factor = num / den
                for l in open_lots:
                    if l.qty:
                        l.cost_per_share = l.cost_per_share / factor
                        l.qty = l.qty * factor

        else:
            # ignore unknown types
            pass

    remaining_qty = sum(l.qty for l in open_lots)
    avg_cost = (sum(l.qty * l.cost_per_share for l in open_lots) / remaining_qty) if remaining_qty else 0.0
    cost_basis_remaining = remaining_qty * avg_cost

    return {
        "remaining_qty": _round(remaining_qty),
        "avg_cost": _round(avg_cost),
        "cost_basis_remaining": _round(cost_basis_remaining),
        "realized_pl_total": _round(realized_pl),
        "dividend_income_total": _round(dividend_income),
        "open_lots": [{"qty": _round(l.qty), "cost_per_share": _round(l.cost_per_share)} for l in open_lots],
    }
