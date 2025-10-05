from __future__ import annotations

import logging
from typing import Any, Dict, List

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.components import persistent_notification as pn

from .const import (
    DOMAIN,
    ENTRY_TYPE,
    ENTRY_TYPE_INVESTMENT,
    ENTRY_TYPE_DEPOT,
    ENTRY_TYPE_INSTRUMENT,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[str] = ["sensor", "select"]  # <-- select hinzugefügt

# Keys in hass.data[DOMAIN]
DATA_TX_STORE = "tx_store"     # Store object
DATA_TX_DATA = "tx_data"       # In-memory dict

# Dispatcher signal
SIGNAL_INVESTMENT_CHANGED = "isin_depot_investment_changed"

# Storage file key and version
STORE_KEY = "isin_depot.transactions"
STORE_VERSION = 2  # {meta, transactions}


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up the isin_depot integration at domain level."""
    hass.data.setdefault(DOMAIN, {})

    if DATA_TX_STORE not in hass.data[DOMAIN]:
        store = Store(hass, STORE_VERSION, STORE_KEY)
        data = await store.async_load() or {}
        if not isinstance(data, dict):
            data = {}
        hass.data[DOMAIN][DATA_TX_STORE] = store
        hass.data[DOMAIN][DATA_TX_DATA] = data
        _LOGGER.debug("isin_depot storage loaded with %s investment records", len(data))

        _register_services(hass)

    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up a single config entry."""
    hass.data.setdefault(DOMAIN, {})

    if DATA_TX_STORE not in hass.data[DOMAIN]:
        store = Store(hass, STORE_VERSION, STORE_KEY)
        data = await store.async_load() or {}
        if not isinstance(data, dict):
            data = {}
        hass.data[DOMAIN][DATA_TX_STORE] = store
        hass.data[DOMAIN][DATA_TX_DATA] = data
        _LOGGER.debug("isin_depot storage (late) loaded with %s investment records", len(data))
        _register_services(hass)

    if entry.data.get(ENTRY_TYPE) == ENTRY_TYPE_INVESTMENT:
        await _ensure_investment_record(hass, entry)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload platforms for a config entry."""
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    return ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Called after a config entry is removed (UI deletion cannot be blocked)."""
    etype = entry.data.get(ENTRY_TYPE)
    if etype == ENTRY_TYPE_DEPOT:
        used_by = _investments_of_depot(hass, entry.entry_id)
        if used_by:
            msg = (
                f"Depot **{entry.title}** wurde gelöscht, obwohl noch {len(used_by)} Investment(s) "
                f"zugeordnet waren. Bitte lösche zuerst alle Investments oder lege das Depot erneut an."
            )
            pn.async_create(hass, msg, title="isin_depot: Abhängigkeiten beim Löschen gefunden")
            _LOGGER.warning("Depot %s removed while %d investments still reference it.", entry.entry_id, len(used_by))

    elif etype == ENTRY_TYPE_INSTRUMENT:
        used_by = _investments_using_instrument(hass, entry.entry_id)
        if used_by:
            msg = (
                f"Instrument **{entry.title}** wurde gelöscht, obwohl noch {len(used_by)} Investment(s) "
                f"darauf referenziert haben. Bitte entferne/aktualisiere diese Investments."
            )
            pn.async_create(hass, msg, title="isin_depot: Abhängigkeiten beim Löschen gefunden")
            _LOGGER.warning("Instrument %s removed while %d investments still reference it.", entry.entry_id, len(used_by))


async def _ensure_investment_record(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Create a storage record for an investment if missing (from entry data).
       If a bootstrap_tx is present in entry.data, append it as first transaction.
    """
    tx_data: Dict[str, Any] = hass.data[DOMAIN][DATA_TX_DATA]
    if entry.entry_id in tx_data:
        return

    depot_id = entry.data.get("parent_id")
    isin = entry.data.get("isin")
    preferred_inst = entry.data.get("instrument_entry_id_preferred")  # optional

    record = {
        "meta": {
            "depot_id": depot_id,
            "isin": isin,
            "instrument_entry_id_preferred": preferred_inst,
        },
        "transactions": [],
    }

    bootstrap = entry.data.get("bootstrap_tx")
    if isinstance(bootstrap, dict):
        tx = {
            "type": str(bootstrap.get("type") or "BUY").upper(),
            "date": str(bootstrap.get("date") or ""),
        }
        for k in ("qty", "price", "fees", "gross", "factor", "numerator", "denominator"):
            if k in bootstrap and bootstrap[k] is not None:
                try:
                    tx[k] = float(bootstrap[k])
                except (TypeError, ValueError):
                    pass
        if bootstrap.get("instrument_entry_id"):
            tx["instrument_entry_id"] = str(bootstrap["instrument_entry_id"])
        record["transactions"].append(tx)

    tx_data[entry.entry_id] = record
    await hass.data[DOMAIN][DATA_TX_STORE].async_save(tx_data)
    _LOGGER.debug("Created storage record for investment %s (bootstrap_tx=%s)", entry.entry_id, bool(bootstrap))
    async_dispatcher_send(hass, SIGNAL_INVESTMENT_CHANGED, entry.entry_id)


def _register_services(hass: HomeAssistant) -> None:
    """Register core services for transactions & safe deletes + preferred instrument."""

    async def _svc_transaction_add(call) -> None:
        data = call.data
        inv_id: str = data.get("investment_entry_id")
        if not inv_id:
            raise HomeAssistantError("investment_entry_id is required")

        tx_data: Dict[str, Any] = hass.data[DOMAIN][DATA_TX_DATA]
        rec = tx_data.get(inv_id)
        if rec is None:
            raise HomeAssistantError("investment not found")

        tx = {
            "type": str(data.get("type") or "").upper(),
            "date": str(data.get("date") or ""),
        }
        # numeric fields
        for k in ("qty", "price", "gross", "fees", "factor", "numerator", "denominator"):
            if k in data and data[k] is not None:
                try:
                    tx[k] = float(data[k])
                except (TypeError, ValueError):
                    raise HomeAssistantError(f"invalid number for {k}")
        # optional: instrument source (informational)
        if "instrument_entry_id" in data and data["instrument_entry_id"]:
            tx["instrument_entry_id"] = str(data["instrument_entry_id"])
        # optional note
        if "note" in data and data["note"] is not None:
            tx["note"] = str(data["note"])

        rec.setdefault("transactions", []).append(tx)
        await hass.data[DOMAIN][DATA_TX_STORE].async_save(tx_data)
        async_dispatcher_send(hass, SIGNAL_INVESTMENT_CHANGED, inv_id)

    async def _svc_investment_buy(call) -> None:
        """Convenience: get-or-create investment by (depot_id, isin), then append BUY."""
        depot_id: str = call.data.get("depot_entry_id")
        isin: str = str(call.data.get("isin") or "").upper()
        qty = call.data.get("qty")
        price = call.data.get("price")
        fees = call.data.get("fees", 0)
        date_str = str(call.data.get("date") or "")
        inst_id = call.data.get("instrument_entry_id")  # source info
        if not depot_id or not isin:
            raise HomeAssistantError("depot_entry_id and isin are required")
        if qty is None or price is None or date_str == "":
            raise HomeAssistantError("qty, price, date are required")

        # find existing investment entry by (depot_id, isin)
        inv_entry = _find_investment_by_depot_isin(hass, depot_id, isin)
        if inv_entry is None:
            # create new entry with bootstrap_tx
            entry_data = {
                "parent_id": depot_id,
                "isin": isin,
                "instrument_entry_id_preferred": inst_id,
                "bootstrap_tx": {
                    "type": "BUY",
                    "date": date_str,
                    "qty": qty,
                    "price": price,
                    "fees": fees,
                    "instrument_entry_id": inst_id,
                },
                ENTRY_TYPE: ENTRY_TYPE_INVESTMENT,
            }
            title = f"{isin}"
            new_entry_id = await hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": "service"},
                data=entry_data,
            )
            _LOGGER.debug("investment_buy started flow for new investment: %s", new_entry_id)
            return

        # storage ready?
        await _ensure_investment_record(hass, inv_entry)

        # append BUY transaction
        await _svc_transaction_add(
            type(
                "Call",
                (),
                {"data": {
                    "investment_entry_id": inv_entry.entry_id,
                    "type": "BUY",
                    "date": date_str,
                    "qty": qty,
                    "price": price,
                    "fees": fees,
                    "instrument_entry_id": inst_id,
                }}
            )
        )

    async def _svc_investment_set_preferred(call) -> None:
        inv_id: str = call.data.get("investment_entry_id")
        inst_id: str = call.data.get("instrument_entry_id")
        if not inv_id or not inst_id:
            raise HomeAssistantError("investment_entry_id and instrument_entry_id are required")

        tx_data: Dict[str, Any] = hass.data[DOMAIN][DATA_TX_DATA]
        rec = tx_data.get(inv_id)
        if not rec:
            raise HomeAssistantError("investment not found")

        rec.setdefault("meta", {})["instrument_entry_id_preferred"] = inst_id
        await hass.data[DOMAIN][DATA_TX_STORE].async_save(tx_data)
        async_dispatcher_send(hass, SIGNAL_INVESTMENT_CHANGED, inv_id)

    async def _svc_investment_delete(call) -> None:
        data = call.data
        inv_id: str = data.get("investment_entry_id")
        if not inv_id:
            raise HomeAssistantError("investment_entry_id is required")

        tx_data: Dict[str, Any] = hass.data[DOMAIN][DATA_TX_DATA]
        if inv_id in tx_data:
            tx_data.pop(inv_id, None)
            await hass.data[DOMAIN][DATA_TX_STORE].async_save(tx_data)
        await _remove_config_entry_if_exists(hass, inv_id)
        async_dispatcher_send(hass, SIGNAL_INVESTMENT_CHANGED, inv_id)

    async def _svc_depot_delete(call) -> None:
        depot_id: str = call.data.get("depot_entry_id")
        if not depot_id:
            raise HomeAssistantError("depot_entry_id is required")

        used_by = _investments_of_depot(hass, depot_id)
        if used_by:
            raise HomeAssistantError(
                f"Depot has {len(used_by)} investment(s). Delete them first. (No cascading delete.)"
            )
        await _remove_config_entry_if_exists(hass, depot_id)

    async def _svc_instrument_delete(call) -> None:
        inst_id: str = call.data.get("instrument_entry_id")
        if not inst_id:
            raise HomeAssistantError("instrument_entry_id is required")

        used_by = _investments_using_instrument(hass, inst_id)
        if used_by:
            raise HomeAssistantError(
                f"Instrument is referenced by {len(used_by)} investment(s). Delete/change those investments first."
            )
        await _remove_config_entry_if_exists(hass, inst_id)

    # register services
    hass.services.async_register(DOMAIN, "transaction_add", _svc_transaction_add)
    hass.services.async_register(DOMAIN, "investment_buy", _svc_investment_buy)
    hass.services.async_register(DOMAIN, "investment_set_preferred", _svc_investment_set_preferred)
    hass.services.async_register(DOMAIN, "investment_delete", _svc_investment_delete)
    hass.services.async_register(DOMAIN, "depot_delete", _svc_depot_delete)
    hass.services.async_register(DOMAIN, "instrument_delete", _svc_instrument_delete)


def _find_investment_by_depot_isin(hass: HomeAssistant, depot_id: str, isin: str) -> ConfigEntry | None:
    isin = (isin or "").upper()
    for e in hass.config_entries.async_entries(DOMAIN):
        if e.data.get(ENTRY_TYPE) == ENTRY_TYPE_INVESTMENT:
            if e.data.get("parent_id") == depot_id and (e.data.get("isin") or "").upper() == isin:
                return e
    return None


def _investments_of_depot(hass: HomeAssistant, depot_entry_id: str) -> List[ConfigEntry]:
    return [
        e for e in hass.config_entries.async_entries(DOMAIN)
        if e.data.get(ENTRY_TYPE) == ENTRY_TYPE_INVESTMENT and e.data.get("parent_id") == depot_entry_id
    ]


def _investments_using_instrument(hass: HomeAssistant, instrument_entry_id: str) -> List[ConfigEntry]:
    result: List[ConfigEntry] = []
    for e in hass.config_entries.async_entries(DOMAIN):
        if e.data.get(ENTRY_TYPE) != ENTRY_TYPE_INVESTMENT:
            continue
        inv_id = e.entry_id
        store = hass.data.get(DOMAIN, {}).get(DATA_TX_DATA, {})
        rec = store.get(inv_id) or {}
        meta = rec.get("meta") or {}
        if meta.get("instrument_entry_id_preferred") == instrument_entry_id:
            result.append(e)
            continue
        for tx in rec.get("transactions") or []:
            if tx.get("instrument_entry_id") == instrument_entry_id:
                result.append(e)
                break
    return result


async def _remove_config_entry_if_exists(hass: HomeAssistant, entry_id: str) -> None:
    """Remove a config entry by id if it exists (best-effort)."""
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry:
        await hass.config_entries.async_remove(entry_id)
