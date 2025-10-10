from __future__ import annotations

import logging

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import (
    CONF_ISIN,
    CONF_PARENT_ID,
    DATA_TX_STORE,
    DOMAIN,
    ENTRY_TYPE,
    ENTRY_TYPE_DEPOT,
    ENTRY_TYPE_INVESTMENT,
    SIGNAL_DEPOT_CHANGED,
    SIGNAL_INVESTMENT_CHANGED,
)
from .helpers_storage import DepotStore, InitialLot, Transaction

_LOGGER = logging.getLogger(__name__)


# ---------- small helpers ----------


def _first_str(v) -> str | None:
    s = str(v) if v is not None else ""
    s = s.strip()
    return s or None


def _extract_depot_entry_id_from_device_identifiers(dev) -> str | None:
    """Depot-Devices deklarieren identifiers: {(DOMAIN, f"depot:{entry_id}")}."""
    if not dev:
        return None
    for domain, ident in dev.identifiers:
        if domain == DOMAIN and isinstance(ident, str) and ident.startswith("depot:"):
            return ident.split("depot:", 1)[-1] or None
    return None


def _normalize_title(s: str) -> str:
    # einfache Normalisierung für Namensvergleich
    return " ".join((s or "").strip().lower().split())


def _find_depot_by_name(hass: HomeAssistant, depot_name: str) -> str:
    """
    Sucht den Depot-ConfigEntry per Titel (case-insensitiv) und liefert dessen entry_id.
    Fehler bei 0 oder >1 Treffern.
    """
    want = _normalize_title(depot_name)
    matches: list[str] = []
    for e in hass.config_entries.async_entries(DOMAIN):
        if e.data.get(ENTRY_TYPE) == ENTRY_TYPE_DEPOT:
            if _normalize_title(e.title or "") == want:
                matches.append(e.entry_id)

    if not matches:
        raise ValueError(f"Kein Depot mit Namen „{depot_name}“ gefunden.")
    if len(matches) > 1:
        raise ValueError(
            f"Mehrere Depots mit Namen „{depot_name}“ gefunden. Bitte eindeutigen Namen verwenden."
        )
    return matches[0]


async def _resolve_investment_entry_id(hass: HomeAssistant, call: ServiceCall) -> str:
    """
    Nutzerfreundliche Auflösung der investment_entry_id (Reihenfolge):
      1) investment_entry_id (direkt)
      2) depot_name + isin  (empfohlen)
      3) investment_entity_id (Entity-Selector)
      4) depot_entry_id + isin
      5) depot_entity_id + isin  (entity -> device -> depot_entry_id)
      6) depot_device_id + isin  (device -> depot_entry_id)
      7) nur isin, falls eindeutig über alle Depots
    """
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)

    # 1) Direkt
    iid = _first_str(call.data.get("investment_entry_id"))
    if iid:
        _LOGGER.debug("Resolver: using direct investment_entry_id=%s", iid)
        return iid

    # 2) Depot-Name + ISIN (empfohlen)
    depot_name = _first_str(call.data.get("depot_name"))
    isin = _first_str(call.data.get("isin"))
    isin_u = isin.upper() if isin else None
    if depot_name and isin_u:
        dep_entry_id = _find_depot_by_name(hass, depot_name)
        _LOGGER.debug(
            "Resolver: depot_name=%s -> depot_entry_id=%s", depot_name, dep_entry_id
        )
        for e in hass.config_entries.async_entries(DOMAIN):
            if e.data.get(ENTRY_TYPE) != ENTRY_TYPE_INVESTMENT:
                continue
            if (
                e.data.get(CONF_PARENT_ID) == dep_entry_id
                and (e.data.get(CONF_ISIN) or "").upper() == isin_u
            ):
                _LOGGER.debug(
                    "Resolver: match investment_entry_id=%s by depot_name+isin",
                    e.entry_id,
                )
                return e.entry_id
        raise ValueError(
            f"Im Depot „{depot_name}“ wurde kein Investment mit ISIN {isin} gefunden."
        )

    # 3) Investment-Entity (Sensor) -> unique_id => entry_id
    ient = _first_str(call.data.get("investment_entity_id"))
    if ient:
        ent = ent_reg.async_get(ient)
        if not ent or not ent.unique_id:
            raise ValueError(
                "investment_entity_id konnte nicht aufgelöst werden (kein Eintrag im Entity-Registry)."
            )
        iid = ent.unique_id.split("_", 1)[0]
        if not iid:
            raise ValueError(
                "Konnte investment_entry_id aus investment_entity_id nicht extrahieren."
            )
        _LOGGER.debug(
            "Resolver: derived investment_entry_id=%s from investment_entity_id=%s",
            iid,
            ient,
        )
        return iid

    # 4) depot_entry_id + isin
    depot_entry_id = _first_str(call.data.get("depot_entry_id"))
    if depot_entry_id and isin_u:
        _LOGGER.debug(
            "Resolver: searching by depot_entry_id=%s + isin=%s", depot_entry_id, isin_u
        )
        for e in hass.config_entries.async_entries(DOMAIN):
            if e.data.get(ENTRY_TYPE) != ENTRY_TYPE_INVESTMENT:
                continue
            if (e.data.get(CONF_PARENT_ID) == depot_entry_id) and (
                (e.data.get(CONF_ISIN) or "").upper() == isin_u
            ):
                _LOGGER.debug("Resolver: match investment_entry_id=%s", e.entry_id)
                return e.entry_id
        raise ValueError(
            "Kein Investment mit der angegebenen ISIN im gewählten Depot gefunden (depot_entry_id)."
        )

    # 5) depot_entity_id + isin
    depot_entity_id = _first_str(call.data.get("depot_entity_id"))
    if depot_entity_id and isin_u:
        ent = ent_reg.async_get(depot_entity_id)
        if not ent or not ent.device_id:
            raise ValueError(
                "depot_entity_id konnte nicht aufgelöst werden (kein Device verknüpft)."
            )
        dev = dev_reg.async_get(ent.device_id)
        dep_entry = _extract_depot_entry_id_from_device_identifiers(dev)
        if not dep_entry:
            raise ValueError(
                "Konnte depot_entry_id aus depot_entity_id nicht extrahieren."
            )
        _LOGGER.debug(
            "Resolver: derived depot_entry_id=%s from depot_entity_id=%s",
            dep_entry,
            depot_entity_id,
        )
        for e in hass.config_entries.async_entries(DOMAIN):
            if e.data.get(ENTRY_TYPE) != ENTRY_TYPE_INVESTMENT:
                continue
            if (e.data.get(CONF_PARENT_ID) == dep_entry) and (
                (e.data.get(CONF_ISIN) or "").upper() == isin_u
            ):
                _LOGGER.debug("Resolver: match investment_entry_id=%s", e.entry_id)
                return e.entry_id
        raise ValueError(
            "Kein Investment mit der angegebenen ISIN im gewählten Depot gefunden (depot_entity_id)."
        )

    # 6) depot_device_id + isin
    depot_device_id = _first_str(call.data.get("depot_device_id"))
    if depot_device_id and isin_u:
        dev = dev_reg.async_get(depot_device_id)
        dep_entry = _extract_depot_entry_id_from_device_identifiers(dev)
        if not dep_entry:
            raise ValueError(
                "Konnte depot_entry_id aus depot_device_id nicht extrahieren."
            )
        _LOGGER.debug(
            "Resolver: derived depot_entry_id=%s from depot_device_id=%s",
            dep_entry,
            depot_device_id,
        )
        for e in hass.config_entries.async_entries(DOMAIN):
            if e.data.get(ENTRY_TYPE) != ENTRY_TYPE_INVESTMENT:
                continue
            if (e.data.get(CONF_PARENT_ID) == dep_entry) and (
                (e.data.get(CONF_ISIN) or "").upper() == isin_u
            ):
                _LOGGER.debug("Resolver: match investment_entry_id=%s", e.entry_id)
                return e.entry_id
        raise ValueError(
            "Kein Investment mit der angegebenen ISIN im gewählten Depot gefunden (depot_device_id)."
        )

    # 7) nur ISIN, wenn eindeutig über alle Depots
    if isin_u:
        candidates = [
            e.entry_id
            for e in hass.config_entries.async_entries(DOMAIN)
            if e.data.get(ENTRY_TYPE) == ENTRY_TYPE_INVESTMENT
            and ((e.data.get(CONF_ISIN) or "").upper() == isin_u)
        ]
        if len(candidates) == 1:
            _LOGGER.debug(
                "Resolver: single match by ISIN=%s -> investment_entry_id=%s",
                isin_u,
                candidates[0],
            )
            return candidates[0]
        if len(candidates) == 0:
            raise ValueError(
                "Kein Investment mit dieser ISIN gefunden. Bitte Depot-Namen angeben."
            )
        raise ValueError(
            "Mehrere Investments mit dieser ISIN gefunden. Bitte Depot-Namen konkretisieren."
        )

    # nichts brauchbares angegeben
    raise ValueError(
        "Bitte mindestens depot_name + isin angeben (oder investment_entry_id / investment_entity_id / Depot-ID + isin)."
    )


async def async_setup_services(hass: HomeAssistant) -> None:
    """Register services on startup."""
    store: DepotStore = hass.data[DOMAIN][DATA_TX_STORE]

    async def _save_and_notify(
        investment_id: str, parent_id: str | None = None
    ) -> None:
        await store.async_save()
        async_dispatcher_send(hass, SIGNAL_INVESTMENT_CHANGED, investment_id)
        if parent_id:
            async_dispatcher_send(hass, SIGNAL_DEPOT_CHANGED, parent_id)

    async def _maybe_set_preferred_instrument(
        investment_id: str, inst_id: str | None
    ) -> None:
        """Set preferred instrument id in storage meta if provided."""
        if not inst_id:
            return
        rec = store.get_raw(investment_id)
        if rec is None:
            store.set_initial_lot(
                investment_id, InitialLot(qty=0.0, price=0.0, fees=0.0, buy_date="")
            )
            rec = store.get_raw(investment_id)
        if rec is not None:
            rec.setdefault("meta", {})["instrument_entry_id_preferred"] = inst_id

    # ---------- Services ----------

    async def svc_investment_update(call: ServiceCall) -> None:
        iid = await _resolve_investment_entry_id(hass, call)
        quantity = call.data.get("quantity")
        buy_price = call.data.get("buy_price")
        fees = call.data.get("fees")
        buy_date = call.data.get("buy_date")
        force = bool(call.data.get("force", False))

        raw = store.get_raw(iid)
        has_tx = bool((raw or {}).get("transactions"))
        if has_tx and not force:
            raise ValueError(
                "Transaktionen vorhanden; setze force=true, um das Initial-Lot zu ändern."
            )

        current = store.get_initial_lot(iid) or InitialLot(
            qty=0.0, price=0.0, fees=0.0, buy_date=buy_date or ""
        )
        lot = InitialLot(
            qty=float(quantity if quantity is not None else current.qty),
            price=float(buy_price if buy_price is not None else current.price),
            fees=float(fees if fees is not None else current.fees),
            buy_date=str(buy_date if buy_date is not None else current.buy_date),
        )
        store.set_initial_lot(iid, lot)
        await _save_and_notify(iid)

    async def svc_investment_delete(call: ServiceCall):
        """
        Unterstützt dry_run: true -> gibt nur {has_transactions: bool} zurück.
        Bei echtem Löschen gibt {deleted: true} zurück.
        """
        iid = await _resolve_investment_entry_id(hass, call)
        force = bool(call.data.get("force", False))
        dry = bool(call.data.get("dry_run", False))
        raw = store.get_raw(iid) or {}
        has_tx = bool(raw.get("transactions"))

        if dry:
            # Rückgabe an den Aufrufer (nur möglich, weil supports_response=True gesetzt ist)
            return {"has_transactions": has_tx}

        if has_tx and not force:
            raise ValueError(
                "Investment hat Transaktionen; Löschen nur mit force=true."
            )

        store.clear_investment(iid)
        await _save_and_notify(iid)
        return {"deleted": True}

    async def svc_transaction_add(call: ServiceCall) -> None:
        iid = await _resolve_investment_entry_id(hass, call)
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
            factor=call.data.get("factor"),
            numerator=call.data.get("numerator"),
            denominator=call.data.get("denominator"),
        )
        store.add_transaction(iid, tx)
        await _maybe_set_preferred_instrument(iid, call.data.get("instrument_entry_id"))
        await _save_and_notify(iid)

    async def svc_investment_sell(call: ServiceCall) -> None:
        iid = await _resolve_investment_entry_id(hass, call)
        date = call.data["date"]
        qty = call.data.get("qty")
        price = call.data.get("price")
        fees = call.data.get("fees")
        store.add_transaction(
            iid,
            Transaction(type="SELL", date=str(date), qty=qty, price=price, fees=fees),
        )
        await _maybe_set_preferred_instrument(iid, call.data.get("instrument_entry_id"))
        await _save_and_notify(iid)

    async def svc_investment_buy(call: ServiceCall) -> None:
        iid = await _resolve_investment_entry_id(hass, call)
        date = call.data["date"]
        qty = call.data.get("qty")
        price = call.data.get("price")
        fees = call.data.get("fees")
        store.add_transaction(
            iid,
            Transaction(type="BUY", date=str(date), qty=qty, price=price, fees=fees),
        )
        await _maybe_set_preferred_instrument(iid, call.data.get("instrument_entry_id"))
        await _save_and_notify(iid)

    async def svc_investment_dividend(call: ServiceCall) -> None:
        iid = await _resolve_investment_entry_id(hass, call)
        date = call.data["date"]
        gross = call.data.get("gross")
        fees = call.data.get("fees")
        store.add_transaction(
            iid, Transaction(type="DIVIDEND", date=str(date), gross=gross, fees=fees)
        )
        await _maybe_set_preferred_instrument(iid, call.data.get("instrument_entry_id"))
        await _save_and_notify(iid)

    async def svc_depot_delete(call: ServiceCall) -> None:
        raise ValueError(
            "Kaskadierendes Löschen ist nicht erlaubt. Bitte zuerst alle Investments des Depots entfernen."
        )

    async def svc_instrument_delete(call: ServiceCall) -> None:
        raise ValueError(
            "Instrument kann nicht automatisch gelöscht werden, wenn Investments darauf verweisen."
        )

    # Register
    hass.services.async_register(DOMAIN, "investment_update", svc_investment_update)
    # WICHTIG: supports_response=True, damit der Handler Daten zurückgeben darf
    hass.services.async_register(
        DOMAIN, "investment_delete", svc_investment_delete, supports_response=True
    )

    hass.services.async_register(DOMAIN, "transaction_add", svc_transaction_add)
    hass.services.async_register(DOMAIN, "investment_sell", svc_investment_sell)
    hass.services.async_register(DOMAIN, "investment_buy", svc_investment_buy)
    hass.services.async_register(DOMAIN, "investment_dividend", svc_investment_dividend)
    hass.services.async_register(DOMAIN, "depot_delete", svc_depot_delete)
    hass.services.async_register(DOMAIN, "instrument_delete", svc_instrument_delete)
