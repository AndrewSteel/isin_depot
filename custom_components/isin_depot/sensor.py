"""
Sensors for isin_depot.

Design goals
------------
- Instrument creates:
  - Main price sensor -> entity_id: sensor.{isin}_price, name "Price"
  - One sub-sensor per exchange -> entity_id: sensor.{isin}_{exchangeCode},
    friendly name "{exchangeCode} ({exchangeName})"
- Device name = ISIN (no exchange/currency suffix).
- Selected exchange/currency comes from the current ConfigEntry.data (instant feedback).
- Price and 'price_change_date' follow the selected exchange immediately
  (coordinator returns them from the chosen item).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    CONF_CURRENCY_SIGN,
    CONF_EXCHANGE_CODE,
    CONF_ISIN,
    CONF_PARENT_ID,
    DATA_TX_DATA,
    DATA_TX_STORE,
    DOMAIN,
    ENTRY_TYPE,
    ENTRY_TYPE_DEPOT,
    ENTRY_TYPE_INSTRUMENT,
    ENTRY_TYPE_INVESTMENT,
    SIGNAL_INVESTMENT_CHANGED,
)
from .coordinator import get_coordinator_for_instrument
from .helpers_storage import InitialLot

_LOGGER = logging.getLogger(__name__)

# ------------------------- helpers -------------------------


def _slug(s: str) -> str:
    """Return a HA-safe slug (lowercase, [a-z0-9_])."""
    return "".join(ch if ch.isalnum() else "_" for ch in (s or "")).lower()


def _eid_price_from_isin(isin: str) -> str:
    return f"sensor.{_slug(isin)}_price"


def _eid_exchange_from_isin(isin: str, code: str) -> str:
    return f"sensor.{_slug(isin)}_{_slug(code)}"


def _get_depot_title(hass: HomeAssistant, depot_id: str | None) -> str:
    if not depot_id:
        return "Depot"
    entry = hass.config_entries.async_get_entry(depot_id)
    return (entry.title if entry else "Depot") or "Depot"


def _matching_instruments(hass: HomeAssistant, isin: str) -> list[ConfigEntry]:
    out: list[ConfigEntry] = []
    isin_u = (isin or "").upper()
    for e in hass.config_entries.async_entries(DOMAIN):
        if e.data.get(ENTRY_TYPE) == ENTRY_TYPE_INSTRUMENT:
            if (e.data.get(CONF_ISIN) or "").upper() == isin_u:
                out.append(e)
    return out


def _preferred_instrument_id(store: dict, inv_entry_id: str) -> str | None:
    rec = store.get(inv_entry_id) or {}
    meta = rec.get("meta") or {}
    return meta.get("instrument_entry_id_preferred")


def _label_for_instrument(e: ConfigEntry) -> str:
    isin = e.data.get(CONF_ISIN) or "—"
    ex = e.data.get(CONF_EXCHANGE_CODE) or "—"
    cur = e.data.get(CONF_CURRENCY_SIGN) or "—"
    return f"{isin} · {ex} · {cur}"


def _flt(x: Any, default: float = 0.0) -> float:
    try:
        if x is None:
            return default
        return float(x)
    except (TypeError, ValueError):
        return default


# ------------------------- setup -------------------------


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up sensors for a config entry."""
    etype = entry.data.get(ENTRY_TYPE)

    # Bootstrap initial lot for investments (robust)
    if etype == ENTRY_TYPE_INVESTMENT:
        store = hass.data.get(DOMAIN, {}).get(DATA_TX_STORE)
        if store:
            boot = entry.data.get("bootstrap_tx") or {}
            rec = store.get_raw(entry.entry_id)

            def _is_empty(r: dict | None) -> bool:
                if r is None:
                    return True
                txs = r.get("transactions") or []
                return len(txs) == 0 and not r.get("initial_lot")

            if boot and _is_empty(rec):
                lot = InitialLot(
                    qty=float(boot.get("qty") or 0.0),
                    price=float(boot.get("price") or 0.0),
                    fees=float(boot.get("fees") or 0.0),
                    buy_date=str(boot.get("date") or ""),
                )
                store.set_initial_lot(entry.entry_id, lot)
                inst_pref = entry.data.get("instrument_entry_id_preferred") or boot.get(
                    "instrument_entry_id"
                )
                rec = store.get_raw(entry.entry_id) or {}
                rec.setdefault("meta", {})
                if inst_pref:
                    rec["meta"]["instrument_entry_id_preferred"] = inst_pref
                await store.async_save()
                _LOGGER.debug(
                    "sensor.bootstrap initial_lot | inv=%s | lot=%s | inst_pref=%s",
                    entry.entry_id,
                    lot,
                    inst_pref,
                )

    entities: list[SensorEntity] = []

    if etype == ENTRY_TYPE_INSTRUMENT:
        isin = entry.data.get(CONF_ISIN) or ""
        price_entity_id = _eid_price_from_isin(isin)
        entities.append(
            InstrumentPriceSensor(hass, entry, desired_entity_id=price_entity_id)
        )

        coord = await get_coordinator_for_instrument(hass, entry.entry_id)
        if coord and getattr(coord, "data", None):
            items = (coord.data or {}).get("items") or []
            _LOGGER.debug(
                "sensor.setup exchanges | entry_id=%s | isin=%s | items_count=%s | codes=%s",
                entry.entry_id,
                isin,
                len(items),
                [str(i.get("exchangeCode") or "") for i in items],
            )
            for it in items:
                ex_code = str(it.get("exchangeCode") or "")
                if not ex_code:
                    continue
                sub_eid = _eid_exchange_from_isin(isin, ex_code)
                entities.append(
                    InstrumentExchangeSensor(
                        hass, entry, ex_code, desired_entity_id=sub_eid
                    )
                )

    elif etype == ENTRY_TYPE_DEPOT:
        entities.append(DepotMarketValueSensor(hass, entry))
        entities.append(DepotTotalValueSensor(hass, entry))

    elif etype == ENTRY_TYPE_INVESTMENT:
        entities.append(InvestmentMarketValueSensor(hass, entry))
        entities.append(InvestmentTotalValueSensor(hass, entry))

    if entities:
        async_add_entities(entities)
        _LOGGER.debug(
            "sensor.setup done | entry_id=%s | entities=%s",
            entry.entry_id,
            len(entities),
        )


# ------------------------- instrument sensors -------------------------


class InstrumentPriceSensor(SensorEntity):
    """Live price sensor for the selected exchange/currency of an instrument."""

    _attr_should_poll = False
    _attr_icon = "mdi:chart-line"

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, *, desired_entity_id: str
    ) -> None:
        """
        Main instrument sensor, state is the 'last' of the user-selected exchange.

        The entity_id is deterministically set at construction time to "sensor.{isin}_price".
        """
        self.hass = hass
        self.entry = entry

        isin = entry.data.get(CONF_ISIN) or "—"

        # Device name: ISIN only
        self._device_info = DeviceInfo(
            identifiers={(DOMAIN, f"instrument:{entry.entry_id}")},
            manufacturer="isin_depot",
            model="Instrument",
            name=isin,
        )

        self.entity_id = desired_entity_id

        self._attr_name = "Price"
        self._attr_unique_id = f"{entry.entry_id}_price"
        self._state: float | None = None

    @property
    def device_info(self) -> DeviceInfo:
        return self._device_info

    @property
    def native_value(self) -> float | None:
        return self._state

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        sel_code = self.entry.data.get(CONF_EXCHANGE_CODE)
        sel_sign = self.entry.data.get(CONF_CURRENCY_SIGN)

        coord = (
            self.hass.data.get(DOMAIN, {})
            .get("coordinators", {})
            .get(f"instrument:{self.entry.entry_id}")
        )
        d = getattr(coord, "data", None) or {}

        ex_name = None
        ex_id = None
        ccy_id = None
        for ex in d.get("exchanges", []) or []:
            if ex.get("exchangeCode") == sel_code:
                ex_name = ex.get("exchangeName")
                ex_id = ex.get("exchangeId")
                ccy_id = ex.get("currencyId")
                break

        attrs = {
            "name": d.get("name"),
            "isin": self.entry.data.get(CONF_ISIN),
            "price_change_date": d.get("priceChangeDate"),
            "additional_meta": d.get("additionalMetaInformation"),
            "selected_currency": {"sign": sel_sign, "id": ccy_id},
            "selected_exchange": {"code": sel_code, "name": ex_name, "id": ex_id},
            # ↓↓↓ NEU: Transparenz für Nutzer
            "market_open": d.get("marketOpen"),
            "effective_update_interval": d.get("effectiveUpdateInterval"),
        }
        _LOGGER.debug(
            "price_sensor.attrs | entry_id=%s | selected_code=%s selected_sign=%s | attrs=%s",
            self.entry.entry_id,
            sel_code,
            sel_sign,
            attrs,
        )
        return attrs

    async def async_added_to_hass(self) -> None:
        coord = await get_coordinator_for_instrument(self.hass, self.entry.entry_id)
        if coord:
            self._update_from_registry()
            coord.async_add_listener(self._on_price_update)

        try:
            ent_reg = er.async_get(self.hass)
            ent_entry = ent_reg.async_get(self.entity_id)
            if ent_entry and ent_entry.device_id:
                dev_reg = dr.async_get(self.hass)
                dev_entry = dev_reg.async_get(ent_entry.device_id)
                want = self.entry.data.get(CONF_ISIN) or dev_entry.name
                if dev_entry and want and dev_entry.name != want:
                    dev_reg.async_update_device(ent_entry.device_id, name=want)
        except Exception:
            _LOGGER.debug("Device name normalize failed for %s", self.entity_id)

    async def async_will_remove_from_hass(self) -> None:
        coord = (
            self.hass.data.get(DOMAIN, {})
            .get("coordinators", {})
            .get(f"instrument:{self.entry.entry_id}")
        )
        if coord:
            try:
                coord.async_remove_listener(self._on_price_update)
            except Exception:
                pass

    @callback
    def _on_price_update(self) -> None:
        # Detailed debug of selected item vs coordinator payload
        try:
            coord = (
                self.hass.data.get(DOMAIN, {})
                .get("coordinators", {})
                .get(f"instrument:{self.entry.entry_id}")
            )
            d = getattr(coord, "data", {}) or {}
            sel_code = self.entry.data.get(CONF_EXCHANGE_CODE)
            item = next(
                (
                    it
                    for it in (d.get("items") or [])
                    if str(it.get("exchangeCode") or "") == str(sel_code or "")
                ),
                None,
            )
            _LOGGER.debug(
                "price_sensor.update | entry_id=%s | sel_code=%s | item_last=%s item_date=%s | coord_price=%s priceChangeDate=%s",
                self.entry.entry_id,
                sel_code,
                (item or {}).get("last"),
                (item or {}).get("date"),
                getattr(coord, "price", None),
                d.get("priceChangeDate"),
            )
        except Exception:
            _LOGGER.debug("price_sensor.update debug failed", exc_info=True)

        self._update_from_registry()
        self.async_write_ha_state()

    def _update_from_registry(self) -> None:
        coord = (
            self.hass.data.get(DOMAIN, {})
            .get("coordinators", {})
            .get(f"instrument:{self.entry.entry_id}")
        )
        price = 0.0
        if coord and getattr(coord, "price", None) is not None:
            try:
                price = float(coord.price)
            except Exception:
                price = 0.0
        self._state = round(price, 6)
        _LOGGER.debug(
            "price_sensor.state | entry_id=%s | state(price)=%s",
            self.entry.entry_id,
            self._state,
        )


class InstrumentExchangeSensor(SensorEntity):
    """Per-exchange live sensor derived from the `exchanges` endpoint."""

    _attr_should_poll = False
    _attr_icon = "mdi:chart-line-variant"

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        exchange_code: str,
        *,
        desired_entity_id: str,
    ) -> None:
        """
        Child sensor for a specific exchange present in `exchanges.items`.

        entity_id is set at construction time to "sensor.{isin}_{exchangeCode}".
        State is the `last` price for that exchange.
        """
        self.hass = hass
        self.entry = entry
        self.exchange_code = exchange_code

        self.entity_id = desired_entity_id

        self._attr_name = f"{exchange_code}"
        self._attr_unique_id = f"{entry.entry_id}_ex_{exchange_code}"

        self._device_info = DeviceInfo(
            identifiers={(DOMAIN, f"instrument:{entry.entry_id}")},
            manufacturer="isin_depot",
            model="Instrument",
        )

        self._state: float | None = None
        self._attrs: dict[str, Any] = {}

    @property
    def device_info(self) -> DeviceInfo:
        return self._device_info

    @property
    def native_value(self) -> float | None:
        return self._state

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self._attrs

    async def async_added_to_hass(self) -> None:
        coord = await get_coordinator_for_instrument(self.hass, self.entry.entry_id)
        if coord:
            self._refresh_from_coord(coord)
            coord.async_add_listener(self._on_update)

    async def async_will_remove_from_hass(self) -> None:
        coord = (
            self.hass.data.get(DOMAIN, {})
            .get("coordinators", {})
            .get(f"instrument:{self.entry.entry_id}")
        )
        if coord:
            try:
                coord.async_remove_listener(self._on_update)
            except Exception:
                pass

    @callback
    def _on_update(self) -> None:
        coord = (
            self.hass.data.get(DOMAIN, {})
            .get("coordinators", {})
            .get(f"instrument:{self.entry.entry_id}")
        )
        if coord:
            self._refresh_from_coord(coord)
            self.async_write_ha_state()

    def _refresh_from_coord(self, coord) -> None:
        """Rebuild state and attributes from the shared coordinator payload."""
        d = getattr(coord, "data", None) or {}

        # Find our exchange item
        item: dict[str, Any] | None = None
        for it in d.get("items") or []:
            if str(it.get("exchangeCode") or "") == self.exchange_code:
                item = it
                break

        last = _flt((item or {}).get("last"))
        self._state = round(last, 6)

        # Mapping details from instrumentheader.exchanges
        ex_map = {}
        for ex in d.get("exchanges") or []:
            if ex.get("exchangeCode") == self.exchange_code:
                ex_map = ex or {}
                break

        exchange_name = (item or {}).get("exchangeName") or ex_map.get("exchangeName")

        label = (
            f"{self.exchange_code} ({exchange_name})"
            if exchange_name
            else f"{self.exchange_code}"
        )
        self._attr_name = label

        try:
            ent_reg = er.async_get(self.hass)
            ent_entry = ent_reg.async_get(self.entity_id)
            if ent_entry and ent_entry.name != label:
                ent_reg.async_update_entity(self.entity_id, name=label)
        except Exception:
            _LOGGER.debug("EntityRegistry name update failed for %s", self.entity_id)

        self._attrs = {
            "exchangeCode": self.exchange_code,
            "exchangeName": exchange_name,
            "bid": (item or {}).get("bid"),
            "ask": (item or {}).get("ask"),
            "last": (item or {}).get("last"),
            "open": (item or {}).get("open"),
            "close": (item or {}).get("close"),
            "bidDate": (item or {}).get("bidDate"),
            "askDate": (item or {}).get("askDate"),
            "lastDate": (item or {}).get("date"),
            "spread": (item or {}).get("spread"),
            "spreadPercent": (item or {}).get("spreadPercent"),
            "turnover": (item or {}).get("turnover"),
            "volume": (item or {}).get("volume"),
            "dailyHigh": (item or {}).get("dailyHigh"),
            "dailyLow": (item or {}).get("dailyLow"),
            "exchangeId": ex_map.get("exchangeId"),
            "currencySymbol": ex_map.get("currencySymbol"),
            "currencyId": ex_map.get("currencyId"),
        }

        _LOGGER.debug(
            "sub_sensor.refresh | entry_id=%s | ex_code=%s | last=%s | lastDate=%s | name=%s | mapped_ids=%s",
            self.entry.entry_id,
            self.exchange_code,
            self._state,
            self._attrs.get("lastDate"),
            exchange_name,
            {
                "exchangeId": ex_map.get("exchangeId"),
                "currencyId": ex_map.get("currencyId"),
            },
        )


# ------------------------- investment/depot sensors -------------------------


@dataclass
class PositionCalc:
    """Computed investment metrics."""

    remaining_qty: float
    market_price: float
    market_value: float
    realized_pnl: float
    dividends_total: float
    fees_total: float


def _sorted_txs(rec: dict) -> list[dict]:
    txs = list(rec.get("transactions") or [])
    try:
        txs.sort(key=lambda t: str(t.get("date") or ""))
    except Exception:
        pass
    return txs


def _fifo_realized_pnl_and_remaining(txs: list[dict]) -> tuple[float, float]:
    lots: list[dict[str, float]] = []
    realized = 0.0
    for t in txs:
        tt = (t.get("type") or "").upper()
        if tt == "BUY":
            q = _flt(t.get("qty"))
            p = _flt(t.get("price"))
            f = _flt(t.get("fees"))
            cps = p + (f / q if q else 0.0)
            lots.append({"q": q, "cps": cps})
        elif tt == "REINVEST":
            gross = _flt(t.get("gross"))
            price = _flt(t.get("price"))
            fees = _flt(t.get("fees"))
            qty = (gross - fees) / price if price else 0.0
            if qty > 0:
                lots.append({"q": qty, "cps": price})
        elif tt == "DIVIDEND":
            pass
        elif tt == "FEE":
            total_qty = sum(x["q"] for x in lots)
            fee = _flt(t.get("fees"))
            if fee and total_qty > 0:
                per_share = fee / total_qty
                for x in lots:
                    x["cps"] += per_share
        elif tt == "SELL":
            qty_to_sell = _flt(t.get("qty"))
            sell_price = _flt(t.get("price"))
            fees = _flt(t.get("fees"))
            remaining = qty_to_sell
            proceeds = qty_to_sell * sell_price - fees
            cost = 0.0
            while remaining > 0 and lots:
                first = lots[0]
                take = min(remaining, first["q"])
                cost += take * first["cps"]
                first["q"] -= take
                remaining -= take
                if first["q"] <= 0.0:
                    lots.pop(0)
            realized += proceeds - cost
    remaining_qty = sum(x["q"] for x in lots)
    return realized, remaining_qty


def _calc_position(rec: dict, market_price: float) -> PositionCalc:
    txs = _sorted_txs(rec)
    realized_pnl, remaining_qty = _fifo_realized_pnl_and_remaining(txs)
    dividends_total = sum(
        _flt(t.get("gross")) - _flt(t.get("fees"))
        for t in txs
        if (t.get("type") or "").upper() == "DIVIDEND"
    )
    fees_total = sum(
        _flt(t.get("fees")) for t in txs if (t.get("type") or "").upper() == "FEE"
    )
    market_value = remaining_qty * _flt(market_price)
    return PositionCalc(
        remaining_qty=remaining_qty,
        market_price=_flt(market_price),
        market_value=market_value,
        realized_pnl=realized_pnl,
        dividends_total=dividends_total,
        fees_total=fees_total,
    )


class _InvestmentBase(SensorEntity):
    """Base class for investment-level sensors."""

    _attr_should_poll = False
    _attr_icon = "mdi:cash"

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, kind: str) -> None:
        self.hass = hass
        self.entry = entry
        self.kind = kind
        self._unsub: callable | None = None

        isin = entry.data.get(CONF_ISIN) or entry.data.get("isin") or "—"
        depot_id = entry.data.get(CONF_PARENT_ID)
        depot = _get_depot_title(hass, depot_id)

        base = f"{depot} {isin} {'market value' if kind == 'market' else 'total value'}"
        self._attr_name = base
        self._attr_unique_id = f"{entry.entry_id}_{kind}_value"

        self._device_info = DeviceInfo(
            identifiers={(DOMAIN, f"depot:{depot_id}")}
            if depot_id
            else {(DOMAIN, "depot:unknown")},
            manufacturer="isin_depot",
            model="Depot",
            name=depot,
        )

        self._state: float | None = None
        self._attrs: dict[str, Any] = {}

    @property
    def device_info(self) -> DeviceInfo:
        return self._device_info

    @property
    def native_value(self) -> float | None:
        return self._state

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self._attrs

    def _coordinator_from_registry(self, instrument_entry_id: str | None):
        if not instrument_entry_id:
            return None
        return (
            self.hass.data.get(DOMAIN, {})
            .get("coordinators", {})
            .get(f"instrument:{instrument_entry_id}")
        )

    def _current_price_and_source(self) -> tuple[float, str | None, str | None]:
        store = self.hass.data.get(DOMAIN, {}).get(DATA_TX_DATA, {})
        inv_id = self.entry.entry_id
        pref_id = _preferred_instrument_id(store, inv_id)

        instrument: ConfigEntry | None = None
        if pref_id:
            instrument = self.hass.config_entries.async_get_entry(pref_id)

        if instrument is None:
            isin = self.entry.data.get("isin") or self.entry.data.get(CONF_ISIN) or ""
            candidates = _matching_instruments(self.hass, isin)
            instrument = candidates[0] if candidates else None

        label = _label_for_instrument(instrument) if instrument else None
        inst_id = instrument.entry_id if instrument else None

        price = 0.0
        if instrument:
            coord = self._coordinator_from_registry(instrument.entry_id)
            if coord and getattr(coord, "price", None) is not None:
                try:
                    price = float(coord.price)
                except Exception:
                    price = 0.0

        return price, inst_id, label

    def _compute(self) -> None:
        price, inst_id, inst_label = self._current_price_and_source()

        store = self.hass.data.get(DOMAIN, {}).get(DATA_TX_DATA, {})
        rec = store.get(self.entry.entry_id) or {"transactions": [], "meta": {}}

        pos = _calc_position(rec, price)

        if self.kind == "market":
            self._state = round(pos.market_value, 2)
        else:
            total_value = (
                pos.market_value
                + pos.realized_pnl
                + pos.dividends_total
                - pos.fees_total
            )
            self._state = round(total_value, 2)

        isin = self.entry.data.get("isin") or self.entry.data.get(CONF_ISIN) or "—"
        depot_id = self.entry.data.get(CONF_PARENT_ID)
        depot = _get_depot_title(self.hass, depot_id)

        self._attrs = {
            "isin": isin,
            "depot": depot,
            "remaining_qty": round(pos.remaining_qty, 6),
            "price": round(pos.market_price, 6),
            "preferred_instrument": inst_id,
            "preferred_instrument_label": inst_label,
            "realized_pnl": round(pos.realized_pnl, 2),
            "dividends_total": round(pos.dividends_total, 2),
            "fees_total": round(pos.fees_total, 2),
        }
        _LOGGER.debug(
            "investment.compute | entry_id=%s | kind=%s | price=%s | state=%s | attrs=%s",
            self.entry.entry_id,
            self.kind,
            price,
            self._state,
            self._attrs,
        )

    async def _ensure_coordinator_ready(self) -> None:
        store = self.hass.data.get(DOMAIN, {}).get(DATA_TX_DATA, {})
        inv_id = self.entry.entry_id
        pref_id = _preferred_instrument_id(store, inv_id)

        inst_id: str | None = None
        if pref_id:
            inst_id = pref_id
        else:
            isin = self.entry.data.get("isin") or self.entry.data.get(CONF_ISIN) or ""
            candidates = _matching_instruments(self.hass, isin)
            inst_id = candidates[0].entry_id if candidates else None

        if inst_id:
            await get_coordinator_for_instrument(self.hass, inst_id)

    async def async_added_to_hass(self) -> None:
        await self._ensure_coordinator_ready()
        self._compute()

        @callback
        def _on_investment_changed(_changed_id: str) -> None:
            self._compute()
            self.async_write_ha_state()

        self._unsub = async_dispatcher_connect(
            self.hass, SIGNAL_INVESTMENT_CHANGED, _on_investment_changed
        )

        _, inst_id, _ = self._current_price_and_source()
        if inst_id:
            coord = self._coordinator_from_registry(inst_id)
            if coord:
                coord.async_add_listener(self._on_price_update)

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub:
            try:
                self._unsub()
            except Exception:
                pass
            self._unsub = None

        _, inst_id, _ = self._current_price_and_source()
        if inst_id:
            coord = self._coordinator_from_registry(inst_id)
            if coord:
                try:
                    coord.async_remove_listener(self._on_price_update)
                except Exception:
                    pass

    @callback
    def _on_price_update(self) -> None:
        self._compute()
        self.async_write_ha_state()


class InvestmentMarketValueSensor(_InvestmentBase):
    """Current market value sensor."""

    _attr_icon = "mdi:cash"

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, entry, kind="market")


class InvestmentTotalValueSensor(_InvestmentBase):
    """Total value sensor: market + realized + dividends - fees."""

    _attr_icon = "mdi:cash-multiple"

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, entry, kind="total")


# ------------------------- depot aggregate sensors -------------------------


class _DepotBase(SensorEntity):
    """Base class for depot aggregate sensors."""

    _attr_should_poll = False

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, kind: str) -> None:
        self.hass = hass
        self.entry = entry
        self.kind = kind  # "market" or "total"

        depot = entry.title or "Depot"
        self._attr_icon = (
            "mdi:briefcase-variant"
            if kind == "market"
            else "mdi:briefcase-variant-outline"
        )
        self._attr_name = f"{depot} {'portfolio market value' if kind == 'market' else 'portfolio total value'}"
        self._attr_unique_id = f"{entry.entry_id}_depot_{kind}"

        self._device_info = DeviceInfo(
            identifiers={(DOMAIN, f"depot:{entry.entry_id}")},
            manufacturer="isin_depot",
            model="Depot",
            name=depot,
        )
        self._state: float | None = None
        self._attrs: dict[str, Any] = {}

        self._unsub_signal: callable | None = None
        self._subscribed_inst_ids: set[str] = set()

    @property
    def device_info(self) -> DeviceInfo:
        return self._device_info

    @property
    def native_value(self) -> float | None:
        return self._state

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self._attrs

    async def _ensure_price_listeners(self) -> None:
        """
        Create coordinators for all instruments in this depot and subscribe to their updates.
        """
        store = self.hass.data.get(DOMAIN, {}).get(DATA_TX_DATA, {})
        target_ids: set[str] = set()

        for e in self.hass.config_entries.async_entries(DOMAIN):
            if e.data.get(ENTRY_TYPE) != ENTRY_TYPE_INVESTMENT:
                continue
            if e.data.get(CONF_PARENT_ID) != self.entry.entry_id:
                continue

            inv_id = e.entry_id
            pref_id = _preferred_instrument_id(store, inv_id)
            if pref_id:
                target_ids.add(pref_id)
                continue

            isin = (e.data.get("isin") or "").upper()
            cand = _matching_instruments(self.hass, isin)
            if cand:
                target_ids.add(cand[0].entry_id)

        # Unsubscribe removed instruments
        for old_id in list(self._subscribed_inst_ids):
            if old_id not in target_ids:
                coord = (
                    self.hass.data.get(DOMAIN, {})
                    .get("coordinators", {})
                    .get(f"instrument:{old_id}")
                )
                if coord:
                    try:
                        coord.async_remove_listener(self._on_price_update)
                    except Exception:
                        pass
                self._subscribed_inst_ids.discard(old_id)

        # Ensure coordinators and subscribe new ones
        for inst_id in target_ids:
            if inst_id in self._subscribed_inst_ids:
                continue
            coord = await get_coordinator_for_instrument(self.hass, inst_id)
            if coord:
                coord.async_add_listener(self._on_price_update)
                self._subscribed_inst_ids.add(inst_id)

    def _coordinator_from_registry(self, instrument_entry_id: str | None):
        if not instrument_entry_id:
            return None
        return (
            self.hass.data.get(DOMAIN, {})
            .get("coordinators", {})
            .get(f"instrument:{instrument_entry_id}")
        )

    def _current_price_for_investment(self, inv_entry: ConfigEntry) -> float:
        """Resolve current price via preferred instrument (or first matching by ISIN)."""
        store = self.hass.data.get(DOMAIN, {}).get(DATA_TX_DATA, {})
        pref_id = _preferred_instrument_id(store, inv_entry.entry_id)

        instrument: ConfigEntry | None = None
        if pref_id:
            instrument = self.hass.config_entries.async_get_entry(pref_id)
        if instrument is None:
            isin = (inv_entry.data.get("isin") or "").upper()
            cand = _matching_instruments(self.hass, isin)
            instrument = cand[0] if cand else None

        if not instrument:
            return 0.0

        coord = self._coordinator_from_registry(instrument.entry_id)
        if not coord:
            return 0.0
        try:
            return float(coord.price or 0.0)
        except Exception:
            return 0.0

    def _compute(self) -> None:
        """Aggregate all investments of this depot into market/total values."""
        investments: list[ConfigEntry] = []
        for e in self.hass.config_entries.async_entries(DOMAIN):
            if (
                e.data.get(ENTRY_TYPE) == ENTRY_TYPE_INVESTMENT
                and e.data.get(CONF_PARENT_ID) == self.entry.entry_id
            ):
                investments.append(e)

        store = self.hass.data.get(DOMAIN, {}).get(DATA_TX_DATA, {})
        market_sum = 0.0
        total_sum = 0.0
        details: list[dict] = []

        for inv in investments:
            rec = store.get(inv.entry_id) or {"transactions": [], "meta": {}}
            price = self._current_price_for_investment(inv)
            pos = _calc_position(rec, price)

            mv = pos.market_value
            tv = (
                pos.market_value
                + pos.realized_pnl
                + pos.dividends_total
                - pos.fees_total
            )
            market_sum += mv
            total_sum += tv

            details.append(
                {
                    "investment_entry_id": inv.entry_id,
                    "isin": inv.data.get("isin"),
                    "market_value": round(mv, 2),
                    "total_value": round(tv, 2),
                    "remaining_qty": round(pos.remaining_qty, 6),
                    "price": round(pos.market_price, 6),
                }
            )

        self._state = round(market_sum if self.kind == "market" else total_sum, 2)
        self._attrs = {"investments": details, "count": len(details)}
        _LOGGER.debug(
            "depot.compute | entry_id=%s | kind=%s | state=%s | count=%s",
            self.entry.entry_id,
            self.kind,
            self._state,
            len(details),
        )

    async def async_added_to_hass(self) -> None:
        await self._ensure_price_listeners()
        self._compute()

        @callback
        def _on_any_investment_changed(_changed_id: str) -> None:
            self.hass.async_create_task(self._ensure_price_listeners())
            self._compute()
            self.async_write_ha_state()

        self._unsub_signal = async_dispatcher_connect(
            self.hass, SIGNAL_INVESTMENT_CHANGED, _on_any_investment_changed
        )

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub_signal:
            try:
                self._unsub_signal()
            except Exception:
                pass
            self._unsub_signal = None

        for inst_id in list(self._subscribed_inst_ids):
            coord = (
                self.hass.data.get(DOMAIN, {})
                .get("coordinators", {})
                .get(f"instrument:{inst_id}")
            )
            if coord:
                try:
                    coord.async_remove_listener(self._on_price_update)
                except Exception:
                    pass
            self._subscribed_inst_ids.discard(inst_id)

    @callback
    def _on_price_update(self) -> None:
        self._compute()
        self.async_write_ha_state()


class DepotMarketValueSensor(_DepotBase):
    """Aggregated market value of all investments in the depot."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, entry, kind="market")


class DepotTotalValueSensor(_DepotBase):
    """Aggregated total value (market + realized + dividends − fees) of the depot."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, entry, kind="total")
