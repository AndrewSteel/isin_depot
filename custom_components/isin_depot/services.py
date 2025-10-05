from __future__ import annotations

from typing import Any, Dict
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers.typing import ConfigType
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .helpers_storage import DepotStore, InitialLot, Transaction
from .model_fifo import derive_fifo_state

DOMAIN = "isin_depot"
DATA_TX_STORE = "tx_store"
SIGNAL_INVESTMENT_CHANGED = f"{DOMAIN}_investment_changed"
SIGNAL_DEPOT_CHANGED = f"{DOMAIN}_depot_changed"

async def async_setup_services(hass: HomeAssistant) -> None:
    """Register services on startup."""
    # Ensure store exists
    store: DepotStore = hass.data[DOMAIN][DATA_TX_STORE]

    async def _save_and_notify(investment_id: str, parent_id: str | None = None) -> None:
        await store.async_save()
        async_dispatcher_send(hass, SIGNAL_INVESTMENT_CHANGED, investment_id)
        if parent_id:
            async_dispatcher_send(hass, SIGNAL_DEPOT_CHANGED, parent_id)

    async def svc_investment_update(call: ServiceCall) -> None:
        iid = call.data["investment_entry_id"]
        quantity = call.data.get("quantity")
        buy_price = call.data.get("buy_price")
        fees = call.data.get("fees")
        buy_date = call.data.get("buy_date")
        force = bool(call.data.get("force", False))

        raw = store.get_raw(iid)
        has_tx = bool((raw or {}).get("transactions"))
        if has_tx and not force:
            raise ValueError("Transaktionen vorhanden; setze force=true, um das Initial-Lot zu ändern.")

        current = store.get_initial_lot(iid) or InitialLot(qty=0.0, price=0.0, fees=0.0, buy_date=buy_date or "")
        lot = InitialLot(
            qty=float(quantity if quantity is not None else current.qty),
            price=float(buy_price if buy_price is not None else current.price),
            fees=float(fees if fees is not None else current.fees),
            buy_date=str(buy_date if buy_date is not None else current.buy_date),
        )
        store.set_initial_lot(iid, lot)

        # parent id is not part of store; sensors/depot totals will recompute on signal
        await _save_and_notify(iid)

    async def svc_investment_delete(call: ServiceCall) -> None:
        iid = call.data["investment_entry_id"]
        force = bool(call.data.get("force", False))
        dry = bool(call.data.get("dry_run", False))
        raw = store.get_raw(iid) or {}
        has_tx = bool(raw.get("transactions"))
        if dry:
            call.response = {"has_transactions": has_tx}
            return
        if has_tx and not force:
            raise ValueError("Investment hat Transaktionen; Löschen nur mit force=true.")
        store.clear_investment(iid)
        await _save_and_notify(iid)

    async def svc_transaction_add(call: ServiceCall) -> None:
        iid = call.data["investment_entry_id"]
        ttype = call.data["type"]
        date = call.data["date"]
        tx = Transaction(
            type=str(ttype),
            date=str(date),
            qty=call.data.get("qty"),
            price=call.data.get("price"),
            gross=call.data.get("gross"),
            fees=call.data.get("fees"),
            note=call.data.get("note"),
            ext_id=call.data.get("ext_id"),
        )
        store.add_transaction(iid, tx)
        await _save_and_notify(iid)

    async def svc_depot_delete(call: ServiceCall) -> None:
        # No cascade delete. Only allowed if no investments exist for this depot -> in sensors/entries
        raise ValueError("Kaskadierendes Löschen ist nicht erlaubt. Bitte zuerst alle Investments des Depots entfernen.")

    async def svc_instrument_delete(call: ServiceCall) -> None:
        # No cascade delete. Only allowed if not referenced
        raise ValueError("Instrument kann nicht automatisch gelöscht werden, wenn Investments darauf verweisen.")

    hass.services.async_register(DOMAIN, "investment_update", svc_investment_update)
    hass.services.async_register(DOMAIN, "investment_delete", svc_investment_delete)
    hass.services.async_register(DOMAIN, "transaction_add", svc_transaction_add)
    hass.services.async_register(DOMAIN, "depot_delete", svc_depot_delete)
    hass.services.async_register(DOMAIN, "instrument_delete", svc_instrument_delete)
