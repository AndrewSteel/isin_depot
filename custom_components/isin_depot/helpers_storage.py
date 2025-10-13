from __future__ import annotations

"""
Persistent transaction storage for isin_depot.

This module provides a small typed wrapper around Home Assistant's Store,
keeping investment transactions and an optional initial lot per investment.

Design goals
------------
- Keep the file schema stable and self-normalizing on load.
- Use simple synchronous mutators (update/delete) and a single async_save().
- Provide utilities to remove whole investments and purge orphans.
- IDs are strings; dates are ISO-like strings (YYYY-MM-DD or ISO 8601).
- All monetary/quantity values are floats; we normalize missing to 0.0.

Public API (DepotStore)
-----------------------
- async_load() -> None
- async_save() -> None
- get_raw(investment_entry_id: str) -> dict | None
- set_initial_lot(investment_entry_id: str, lot: InitialLot) -> None
- add_transaction(investment_entry_id: str, tx: Transaction) -> str
- update_transaction(investment_entry_id: str, tx_id: str, **fields) -> bool
- delete_transaction(investment_entry_id: str, tx_id: str) -> bool
- remove_investment(investment_entry_id: str) -> None
- remove_transaction(investment_entry_id: str, tx_id: str) -> bool
- purge_orphans(hass: HomeAssistant) -> int
"""

import uuid
from dataclasses import dataclass
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

# -----------------------------
# Public constants (imported elsewhere)
# -----------------------------
STORAGE_KEY = "isin_depot.transactions"

# We keep a fixed version and normalize on load. No migrate_func is needed for now.
DEFAULT_STORAGE_VERSION = 2


# -----------------------------
# Small helpers
# -----------------------------
def _flt(v: Any) -> float:
    try:
        if v is None:
            return 0.0
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _norm_iso_date(s: Any) -> str:
    """Return a best-effort normalized date string (keep as-is if falsy)."""
    if not s:
        return ""
    return str(s)


def _new_tx_id(existing: set[str]) -> str:
    """Generate a new UUID-like transaction id not in 'existing'."""
    while True:
        cand = str(uuid.uuid4())
        if cand not in existing:
            return cand


def _ensure_record_shape(rec: dict) -> dict:
    """
    Normalize an investment record to:
      {
        "initial_lot": {"qty":0.0,"price":0.0,"fees":0.0,"buy_date":""},
        "transactions": [ { id:uuid, type, date, ... }, ... ],
        "meta": {}
      }
    """
    if not isinstance(rec, dict):
        rec = {}
    if "initial_lot" not in rec or not isinstance(rec.get("initial_lot"), dict):
        rec["initial_lot"] = {"qty": 0.0, "price": 0.0, "fees": 0.0, "buy_date": ""}
    else:
        il = rec["initial_lot"]
        il["qty"] = _flt(il.get("qty"))
        il["price"] = _flt(il.get("price"))
        il["fees"] = _flt(il.get("fees"))
        il["buy_date"] = _norm_iso_date(il.get("buy_date"))

    if "transactions" not in rec or not isinstance(rec.get("transactions"), list):
        rec["transactions"] = []
    else:
        txs = []
        existing_ids: set[str] = set()
        for t in rec["transactions"]:
            if not isinstance(t, dict):
                continue
            tid = t.get("id") or _new_tx_id(existing_ids)
            tid = str(tid)
            existing_ids.add(tid)
            txs.append(
                {
                    "id": tid,
                    "type": str(t.get("type") or "").upper(),
                    "date": _norm_iso_date(t.get("date")),
                    "qty": _flt(t.get("qty")),
                    "price": _flt(t.get("price")),
                    "gross": _flt(t.get("gross")),
                    "fees": _flt(t.get("fees")),
                    "note": (t.get("note") or ""),
                    "ext_id": (t.get("ext_id") or ""),
                    "factor": _flt(t.get("factor")),
                    "numerator": _flt(t.get("numerator")),
                    "denominator": _flt(t.get("denominator")),
                }
            )
        rec["transactions"] = txs

    if "meta" not in rec or not isinstance(rec.get("meta"), dict):
        rec["meta"] = {}

    return rec


# -----------------------------
# Data classes
# -----------------------------
@dataclass
class InitialLot:
    """Initial lot to seed a position (qty at price with fees on buy_date)."""

    qty: float = 0.0
    price: float = 0.0
    fees: float = 0.0
    buy_date: str = ""


@dataclass
class Transaction:
    """
    A normalized transaction entry.

    Supported fields:
    - type:       BUY | SELL | DIVIDEND | FEE | REINVEST | SPLIT | MERGE | ...
    - date:       ISO string
    - qty:        numeric (shares). For DIVIDEND/FEE may be 0.0
    - price:      price per share (for BUY/SELL/REINVEST etc.)
    - gross:      gross amount (for DIVIDEND etc.)
    - fees:       fees amount
    - note:       free text
    - ext_id:     external id for idempotency or matching
    - factor/numerator/denominator: optional corporate action details
    - id:         optional custom id (usually auto-generated)
    """

    type: str
    date: str

    qty: float | None = None
    price: float | None = None
    gross: float | None = None
    fees: float | None = None

    note: str | None = None
    ext_id: str | None = None

    factor: float | None = None
    numerator: float | None = None
    denominator: float | None = None

    id: str | None = None


# -----------------------------
# Store
# -----------------------------
class DepotStore:
    """Home Assistant backed storage for isin_depot transactions."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store = Store(hass, DEFAULT_STORAGE_VERSION, STORAGE_KEY)
        self._data: dict[str, dict] = {}

    # --------- HA I/O ---------
    async def async_load(self) -> None:
        """Load in-memory data from disk and normalize."""
        raw = await self._store.async_load()
        if not raw:
            self._data = {}
            return
        if not isinstance(raw, dict):
            raw = {}
        # normalize each record
        out: dict[str, dict] = {}
        for iid, rec in raw.items():
            try:
                out[str(iid)] = _ensure_record_shape(rec or {})
            except Exception:
                out[str(iid)] = {
                    "initial_lot": {
                        "qty": 0.0,
                        "price": 0.0,
                        "fees": 0.0,
                        "buy_date": "",
                    },
                    "transactions": [],
                    "meta": {},
                }
        self._data = out

    async def async_save(self) -> None:
        """Persist current in-memory data to disk."""
        await self._store.async_save(self._data)

    # --------- Accessors ---------
    def get_raw(self, investment_entry_id: str) -> dict | None:
        """Return raw record for an investment or None if unknown."""
        return self._data.get(investment_entry_id)

    def _ensure_investment_record(self, investment_entry_id: str) -> dict:
        rec = self._data.get(investment_entry_id)
        if rec is None:
            rec = _ensure_record_shape({})
            self._data[investment_entry_id] = rec
        return rec

    # --------- Initial lot ---------
    def set_initial_lot(self, investment_entry_id: str, lot: InitialLot) -> None:
        """Set or replace the initial lot for an investment."""
        rec = self._ensure_investment_record(investment_entry_id)
        rec["initial_lot"] = {
            "qty": _flt(lot.qty),
            "price": _flt(lot.price),
            "fees": _flt(lot.fees),
            "buy_date": _norm_iso_date(lot.buy_date),
        }

    # --------- Transactions ---------
    def add_transaction(self, investment_entry_id: str, tx: Transaction) -> str:
        """
        Add a new transaction and return its generated id.

        Only allowed keys are persisted; missing numeric values become 0.0.
        """
        rec = self._ensure_investment_record(investment_entry_id)
        t = {
            "type": str(tx.type or "").upper(),
            "date": _norm_iso_date(tx.date),
            "qty": _flt(tx.qty),
            "price": _flt(tx.price),
            "gross": _flt(tx.gross),
            "fees": _flt(tx.fees),
            "note": tx.note or "",
            "ext_id": tx.ext_id or "",
            "factor": _flt(tx.factor),
            "numerator": _flt(tx.numerator),
            "denominator": _flt(tx.denominator),
        }

        # Auto id
        existing_ids = {
            str(x.get("id"))
            for x in rec.setdefault("transactions", [])
            if isinstance(x, dict)
        }
        t["id"] = tx.id if tx.id else _new_tx_id(existing_ids)

        rec["transactions"].append(t)
        return t["id"]

    def update_transaction(
        self, investment_entry_id: str, tx_id: str, **fields: Any
    ) -> bool:
        """
        Update allowed fields of a transaction; returns True if updated.

        Allowed fields: type, date, qty, price, gross, fees, note, ext_id, factor, numerator, denominator.
        """
        rec = self._data.get(investment_entry_id)
        if not rec:
            return False
        txs = rec.get("transactions") or []
        for t in txs:
            if t.get("id") == tx_id:
                for k in (
                    "type",
                    "date",
                    "qty",
                    "price",
                    "gross",
                    "fees",
                    "note",
                    "ext_id",
                    "factor",
                    "numerator",
                    "denominator",
                ):
                    if k in fields:
                        if k in (
                            "qty",
                            "price",
                            "gross",
                            "fees",
                            "factor",
                            "numerator",
                            "denominator",
                        ):
                            t[k] = _flt(fields.get(k))
                        elif k == "date":
                            t[k] = _norm_iso_date(fields.get(k))
                        elif k == "type":
                            t[k] = str(fields.get(k) or "").upper()
                        else:
                            t[k] = fields.get(k) or ""
                # auto-calc gross for SELL if qty/price given and no gross provided
                if t.get("type") == "SELL":
                    q = _flt(t.get("qty"))
                    p = _flt(t.get("price"))
                    if _flt(fields.get("gross")) == 0.0 and q and p:
                        t["gross"] = q * p
                return True
        return False

    def delete_transaction(self, investment_entry_id: str, tx_id: str) -> bool:
        """Delete a transaction by id. Returns True if removed."""
        rec = self._data.get(investment_entry_id)
        if not rec:
            return False
        txs = rec.get("transactions") or []
        idx = next((i for i, t in enumerate(txs) if t.get("id") == tx_id), None)
        if idx is None:
            return False
        txs.pop(idx)
        return True

    # --------- Removals / house-keeping ---------
    def remove_investment(self, investment_entry_id: str) -> None:
        """Remove a whole investment (initial lot + transactions)."""
        if investment_entry_id in self._data:
            self._data.pop(investment_entry_id, None)

    def remove_transaction(self, investment_entry_id: str, tx_id: str) -> bool:
        """Remove a single transaction by id; returns True when removed."""
        return self.delete_transaction(investment_entry_id, tx_id)

    def purge_orphans(self, hass: HomeAssistant) -> int:
        """
        Drop store entries whose ConfigEntries no longer exist. Returns count removed.
        """
        from .const import DOMAIN  # local import to avoid cycles

        valid_ids = {e.entry_id for e in hass.config_entries.async_entries(DOMAIN)}
        to_del = [iid for iid in list(self._data.keys()) if iid not in valid_ids]
        for iid in to_del:
            self._data.pop(iid, None)
        return len(to_del)
