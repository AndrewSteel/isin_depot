from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Any, Dict, List, Optional
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

STORAGE_VERSION = 1
STORAGE_KEY = "isin_depot.transactions"

@dataclass
class InitialLot:
    qty: float
    price: float
    fees: float
    buy_date: str  # ISO date

@dataclass
class Transaction:
    type: str              # BUY | SELL | DIVIDEND | REINVEST | FEE | SPLIT
    date: str              # ISO datetime
    qty: float | None = None
    price: float | None = None
    gross: float | None = None
    fees: float | None = None
    note: str | None = None
    ext_id: str | None = None

class DepotStore:
    """Tiny wrapper around HA Store for per-investment transactions & initial lot."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self._store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self._data: Dict[str, Dict[str, Any]] = {}  # investment_entry_id -> {initial_lot, transactions}

    async def async_load(self) -> None:
        data = await self._store.async_load()
        if isinstance(data, dict):
            self._data = data
        else:
            self._data = {}

    async def async_save(self) -> None:
        await self._store.async_save(self._data)

    # ----- CRUD -----
    def ensure_investment(self, investment_entry_id: str, default_initial: Optional[InitialLot] = None) -> None:
        self._data.setdefault(investment_entry_id, {
            "initial_lot": asdict(default_initial) if default_initial else None,
            "transactions": []
        })

    def get_raw(self, investment_entry_id: str) -> Dict[str, Any] | None:
        return self._data.get(investment_entry_id)

    def set_initial_lot(self, investment_entry_id: str, lot: InitialLot) -> None:
        self.ensure_investment(investment_entry_id, default_initial=lot)
        self._data[investment_entry_id]["initial_lot"] = asdict(lot)

    def get_initial_lot(self, investment_entry_id: str) -> Optional[InitialLot]:
        raw = self._data.get(investment_entry_id, {}).get("initial_lot")
        if not raw:
            return None
        return InitialLot(**raw)

    def list_transactions(self, investment_entry_id: str) -> List[Transaction]:
        items = self._data.get(investment_entry_id, {}).get("transactions", [])
        return [Transaction(**t) for t in items]

    def add_transaction(self, investment_entry_id: str, tx: Transaction) -> None:
        self.ensure_investment(investment_entry_id)
        # Idempotency on ext_id if provided
        if tx.ext_id:
            for existing in self._data[investment_entry_id]["transactions"]:
                if existing.get("ext_id") == tx.ext_id:
                    return
        self._data[investment_entry_id]["transactions"].append(asdict(tx))

    def clear_investment(self, investment_entry_id: str) -> None:
        if investment_entry_id in self._data:
            del self._data[investment_entry_id]

    def all_investments(self) -> List[str]:
        return list(self._data.keys())
