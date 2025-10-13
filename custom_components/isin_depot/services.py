from __future__ import annotations

"""
Service handlers for isin_depot.

Principles
----------
- Always return structured dict responses and (optionally) publish them to a result sensor for n8n.
- All storage mutations are synchronous on the DepotStore; only `async_save()` is awaited.
- We resolve investments either by explicit `investment_entry_id`, or by (`isin` + optional `depot_entry_id`).

Exposed services (selection)
----------------------------
- isin_depot.transaction_add / update / delete / show
- isin_depot.investment_buy / sell / dividend
- isin_depot.depot_delete
- isin_depot.instrument_delete
"""

import logging
from typing import Any

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import (
    CONF_ISIN,
    CONF_PARENT_ID,
    DATA_TX_STORE,
    DOMAIN,
    ENTRY_TYPE,
    ENTRY_TYPE_INVESTMENT,
    SIGNAL_INVESTMENT_CHANGED,
)
from .helpers_storage import DepotStore, Transaction

_LOGGER = logging.getLogger(__name__)

# --- helpers ---------------------------------------------------------------


def _first_str(v) -> str | None:
    """Return the first non-empty string from list/tuple or a stripped string."""
    if v is None:
        return None
    if isinstance(v, (list, tuple)):
        v = v[0] if v else None
    if v is None:
        return None
    s = str(v).strip()
    return s or None


async def _resolve_investment_entry_id(
    hass: HomeAssistant, call: ServiceCall
) -> str | None:
    """
    Resolve an investment entry_id from service data.

    Priority:
    1) investment_entry_id (direct)
    2) (isin [+ depot_entry_id]) → unique match among ENTRY_TYPE_INVESTMENT
    """
    iid = _first_str(call.data.get("investment_entry_id"))
    if iid:
        return iid

    isin = _first_str(call.data.get("isin"))
    depot_id = _first_str(call.data.get("depot_entry_id")) or _first_str(
        call.data.get("parent_entry_id")
    )
    if not isin:
        return None

    matches = []
    for e in hass.config_entries.async_entries(DOMAIN):
        if e.data.get(ENTRY_TYPE) != ENTRY_TYPE_INVESTMENT:
            continue
        e_isin = (e.data.get("isin") or e.data.get(CONF_ISIN) or "").strip()
        if e_isin != isin:
            continue
        if depot_id and e.data.get(CONF_PARENT_ID) != depot_id:
            continue
        matches.append(e)

    if len(matches) == 1:
        return matches[0].entry_id
    return None  # ambiguous or not found


def _publish_result_state(
    hass: HomeAssistant, sensor_entity_id: str, payload: dict
) -> None:
    """
    Publish a short-lived state for n8n pickup. Best-effort; ignore errors.

    This writes the state machine directly; in production you may want a dedicated
    entity to capture the last result (eg. sensor.isin_depot_last_result).
    """
    try:
        hass.states.async_set(sensor_entity_id, payload.get("ok", False), payload)
    except Exception:  # best effort
        _LOGGER.debug("Result publish failed for %s", sensor_entity_id)


def _maybe_publish(call: ServiceCall, payload: dict) -> None:
    """Publish to the optional `result_entity_id` provided by the caller."""
    hass: HomeAssistant = call.hass  # type: ignore[attr-defined]
    result_eid = _first_str(call.data.get("result_entity_id"))
    if result_eid:
        _publish_result_state(hass, result_eid, payload)


async def async_setup_services(hass: HomeAssistant) -> None:
    """
    Register all services for isin_depot.

    This function should be called from __init__.py during integration setup.
    """
    store: DepotStore = hass.data.get(DOMAIN, {}).get(DATA_TX_STORE)  # type: ignore[assignment]

    async def _save_and_notify(investment_entry_id: str | None) -> None:
        if store:
            await store.async_save()
        if investment_entry_id:
            async_dispatcher_send(hass, SIGNAL_INVESTMENT_CHANGED, investment_entry_id)

    # -------------------- basic helpers (optional) --------------------

    async def svc_investment_buy(call: ServiceCall) -> dict:
        """Convenience: add a BUY transaction via service interface."""
        iid = await _resolve_investment_entry_id(hass, call)
        if not iid:
            payload = {
                "ok": False,
                "error": "Cannot resolve investment_entry_id. Provide investment_entry_id or (isin [+ depot_entry_id]).",
            }
            _maybe_publish(call, payload)
            return payload

        try:
            tx_id = store.add_transaction(
                iid,
                Transaction(
                    type="BUY",
                    date=str(call.data["date"]),
                    qty=call.data.get("qty"),
                    price=call.data.get("price"),
                    fees=call.data.get("fees"),
                    note=call.data.get("note"),
                    ext_id=call.data.get("ext_id"),
                ),
            )
            await _save_and_notify(iid)
            payload = {"ok": True, "transaction_id": tx_id}
        except Exception as ex:
            payload = {"ok": False, "error": f"{ex}"}
        _maybe_publish(call, payload)
        return payload

    async def svc_investment_sell(call: ServiceCall) -> dict:
        """Convenience: add a SELL transaction."""
        iid = await _resolve_investment_entry_id(hass, call)
        if not iid:
            payload = {
                "ok": False,
                "error": "Cannot resolve investment_entry_id. Provide investment_entry_id or (isin [+ depot_entry_id]).",
            }
            _maybe_publish(call, payload)
            return payload

        try:
            tx_id = store.add_transaction(
                iid,
                Transaction(
                    type="SELL",
                    date=str(call.data["date"]),
                    qty=call.data.get("qty"),
                    price=call.data.get("price"),
                    gross=call.data.get("gross"),
                    fees=call.data.get("fees"),
                    note=call.data.get("note"),
                    ext_id=call.data.get("ext_id"),
                ),
            )
            await _save_and_notify(iid)
            payload = {"ok": True, "transaction_id": tx_id}
        except Exception as ex:
            payload = {"ok": False, "error": f"{ex}"}
        _maybe_publish(call, payload)
        return payload

    async def svc_investment_dividend(call: ServiceCall) -> dict:
        """Convenience: add a DIVIDEND transaction."""
        iid = await _resolve_investment_entry_id(hass, call)
        if not iid:
            payload = {
                "ok": False,
                "error": "Cannot resolve investment_entry_id. Provide investment_entry_id or (isin [+ depot_entry_id]).",
            }
            _maybe_publish(call, payload)
            return payload

        try:
            tx_id = store.add_transaction(
                iid,
                Transaction(
                    type="DIVIDEND",
                    date=str(call.data["date"]),
                    gross=call.data.get("gross"),
                    fees=call.data.get("fees"),
                    note=call.data.get("note"),
                    ext_id=call.data.get("ext_id"),
                ),
            )
            await _save_and_notify(iid)
            payload = {"ok": True, "transaction_id": tx_id}
        except Exception as ex:
            payload = {"ok": False, "error": f"{ex}"}
        _maybe_publish(call, payload)
        return payload

    # -------------------- generic transactions --------------------

    async def svc_transaction_add(call: ServiceCall) -> dict[str, Any]:
        """Add a transaction to an existing investment."""
        iid = await _resolve_investment_entry_id(hass, call)
        if not iid:
            payload = {
                "ok": False,
                "error": "Cannot resolve investment. Provide investment_entry_id or (isin [+ depot_entry_id]).",
            }
            _maybe_publish(call, payload)
            return payload

        try:
            ttype = call.data["type"]
            date = call.data["date"]
        except KeyError as ex:
            payload = {"ok": False, "error": f"Missing field: {ex}"}
            _maybe_publish(call, payload)
            return payload

        try:
            tx_id = store.add_transaction(
                iid,
                Transaction(
                    type=str(ttype),
                    date=str(date),
                    qty=call.data.get("qty"),
                    price=call.data.get("price"),
                    gross=call.data.get("gross"),
                    fees=call.data.get("fees"),
                    note=call.data.get("note"),
                    ext_id=call.data.get("ext_id"),
                    factor=call.data.get("factor"),
                    numerator=call.data.get("numerator"),
                    denominator=call.data.get("denominator"),
                ),
            )
            await _save_and_notify(iid)
            payload = {"ok": True, "transaction_id": tx_id}
        except Exception as ex:
            payload = {"ok": False, "error": f"{ex}"}

        _maybe_publish(call, payload)
        return payload

    async def svc_transaction_update(call: ServiceCall) -> dict[str, Any]:
        """Update a transaction (by transaction_id or ext_id [+ optional date])."""
        iid = await _resolve_investment_entry_id(hass, call)
        if not iid:
            payload = {
                "ok": False,
                "error": "Cannot resolve investment. Provide investment_entry_id or (isin [+ depot_entry_id]).",
            }
            _maybe_publish(call, payload)
            return payload

        tx_id = _first_str(call.data.get("transaction_id"))
        ext_id_lookup = _first_str(call.data.get("ext_id"))
        match_date = _first_str(call.data.get("date"))

        target_id: str | None = None
        rec = store.get_raw(iid) or {}
        txs = rec.get("transactions") or []

        if tx_id:
            target_id = tx_id
        elif ext_id_lookup:
            cand = [
                t
                for t in txs
                if (str(t.get("ext_id") or "") == ext_id_lookup)
                and (match_date is None or str(t.get("date") or "") == match_date)
            ]
            if len(cand) == 1:
                target_id = cand[0].get("id")
            elif len(cand) == 0:
                payload = {
                    "ok": False,
                    "error": "No transaction with given ext_id/date.",
                }
                _maybe_publish(call, payload)
                return payload
            else:
                payload = {
                    "ok": False,
                    "error": "Multiple transactions with this ext_id. Use transaction_id.",
                }
                _maybe_publish(call, payload)
                return payload
        else:
            payload = {
                "ok": False,
                "error": "Provide transaction_id OR ext_id (+ optional date).",
            }
            _maybe_publish(call, payload)
            return payload

        # Prepare allowed update fields
        fields: dict[str, Any] = {}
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
            if k in call.data:
                fields[k] = call.data[k]
        if not fields:
            payload = {"ok": False, "error": "No updatable fields provided."}
            _maybe_publish(call, payload)
            return payload

        ok = store.update_transaction(iid, target_id, **fields)
        if not ok:
            payload = {"ok": False, "error": "Transaction not found or not updated."}
            _maybe_publish(call, payload)
            return payload

        await _save_and_notify(iid)
        payload = {"ok": True, "transaction_id": target_id}
        _maybe_publish(call, payload)
        return payload

    async def svc_transaction_delete(call: ServiceCall) -> dict[str, Any]:
        """Delete a transaction (by transaction_id or ext_id [+ optional date])."""
        iid = await _resolve_investment_entry_id(hass, call)
        if not iid:
            payload = {
                "ok": False,
                "error": "Cannot resolve investment. Provide investment_entry_id or (isin [+ depot_entry_id]).",
            }
            _maybe_publish(call, payload)
            return payload

        tx_id = _first_str(call.data.get("transaction_id"))
        ext_id_lookup = _first_str(call.data.get("ext_id"))
        match_date = _first_str(call.data.get("date"))

        target_id: str | None = None
        rec = store.get_raw(iid) or {}
        txs = rec.get("transactions") or []

        if tx_id:
            target_id = tx_id
        elif ext_id_lookup:
            cand = [
                t
                for t in txs
                if (str(t.get("ext_id") or "") == ext_id_lookup)
                and (match_date is None or str(t.get("date") or "") == match_date)
            ]
            if len(cand) == 1:
                target_id = cand[0].get("id")
            elif len(cand) == 0:
                payload = {
                    "ok": False,
                    "error": "No transaction with given ext_id/date.",
                }
                _maybe_publish(call, payload)
                return payload
            else:
                payload = {
                    "ok": False,
                    "error": "Multiple transactions with this ext_id. Use transaction_id.",
                }
                _maybe_publish(call, payload)
                return payload
        else:
            payload = {
                "ok": False,
                "error": "Provide transaction_id OR ext_id (+ optional date).",
            }
            _maybe_publish(call, payload)
            return payload

        ok = store.delete_transaction(iid, target_id)
        if not ok:
            payload = {"ok": False, "error": "Transaction not found or not deleted."}
            _maybe_publish(call, payload)
            return payload

        await _save_and_notify(iid)
        payload = {"ok": True, "transaction_id": target_id}
        _maybe_publish(call, payload)
        return payload

    # -------------------- show (debug/automation) --------------------

    async def svc_transaction_show(call: ServiceCall) -> dict[str, Any]:
        """Return the current investment record (initial lot + transactions)."""
        iid = await _resolve_investment_entry_id(hass, call)
        if not iid:
            payload = {
                "ok": False,
                "error": "Cannot resolve investment. Provide investment_entry_id or (isin [+ depot_entry_id]).",
            }
            _maybe_publish(call, payload)
            return payload

        rec = store.get_raw(iid) or {
            "initial_lot": {"qty": 0.0, "price": 0.0, "fees": 0.0, "buy_date": ""},
            "transactions": [],
            "meta": {},
        }
        payload = {"ok": True, "investment_entry_id": iid, **rec}
        _maybe_publish(call, payload)
        return payload

    # -------------------- delete wrappers --------------------

    async def svc_depot_delete(call: ServiceCall) -> dict[str, Any]:
        """
        (Wrapper) delete a depot: ensures its investments are removed from storage.

        NOTE: This does NOT remove the ConfigEntry itself; user removes it via UI.
        """
        depot_id = _first_str(call.data.get("depot_entry_id"))
        if not depot_id:
            return {"ok": False, "error": "Please provide depot_entry_id."}

        # remove all investments for this depot
        removed = 0
        for e in hass.config_entries.async_entries(DOMAIN):
            if (
                e.data.get(ENTRY_TYPE) == ENTRY_TYPE_INVESTMENT
                and e.data.get(CONF_PARENT_ID) == depot_id
            ):
                store.remove_investment(e.entry_id)
                removed += 1
        await store.async_save()
        return {"ok": True, "removed_investments": removed}

    async def svc_instrument_delete(call: ServiceCall) -> dict[str, Any]:
        """
        (Wrapper) instrument delete hook – currently no persistent storage is tied
        directly to instruments; this is a placeholder to keep service parity.
        """
        return {"ok": True}

    # -------------------- register --------------------

    hass.services.async_register(
        DOMAIN, "transaction_add", svc_transaction_add, supports_response=True
    )
    hass.services.async_register(
        DOMAIN, "transaction_update", svc_transaction_update, supports_response=True
    )
    hass.services.async_register(
        DOMAIN, "transaction_delete", svc_transaction_delete, supports_response=True
    )
    hass.services.async_register(
        DOMAIN, "transaction_show", svc_transaction_show, supports_response=True
    )

    hass.services.async_register(DOMAIN, "investment_sell", svc_investment_sell)
    hass.services.async_register(DOMAIN, "investment_buy", svc_investment_buy)
    hass.services.async_register(DOMAIN, "investment_dividend", svc_investment_dividend)

    hass.services.async_register(DOMAIN, "depot_delete", svc_depot_delete)
    hass.services.async_register(DOMAIN, "instrument_delete", svc_instrument_delete)
