from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.core import HomeAssistant, callback
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .const import (
    DOMAIN,
    CONF_CURRENCY,
    CONF_CURRENCY_SIGN,
    CONF_EXCHANGE_CODE,
    CONF_ISIN,
    CONF_PARENT_ID,
    ENTRY_TYPE,
    ENTRY_TYPE_DEPOT,
    ENTRY_TYPE_INSTRUMENT,
    ENTRY_TYPE_INVESTMENT,
    DEFAULT_UPDATE_INTERVAL,
)

from . import DATA_TX_STORE, DATA_TX_DATA, SIGNAL_INVESTMENT_CHANGED
from .coordinator import QuotesCoordinator

_LOGGER = logging.getLogger(__name__)

INSTRUMENT_HUB_DEVICE_ID = "instrument_hub"
INSTRUMENT_HUB_DEVICE_NAME = "Instruments"  # virtual device for all instruments


# ---------- Coordinator helpers ----------

async def _ensure_instrument_coordinator(hass: HomeAssistant, entry: ConfigEntry) -> QuotesCoordinator:
    """Ensure a coordinator exists per instrument entry."""
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN].setdefault("data_store", {})
    per_entry = hass.data[DOMAIN]["data_store"]
    store = per_entry.get(entry.entry_id)
    if store and store.get("coordinator"):
        return store["coordinator"]  # type: ignore[return-value]

    cfg = {**entry.data, **(entry.options or {})}
    cfg.setdefault("update_interval", DEFAULT_UPDATE_INTERVAL)
    coord = QuotesCoordinator(hass, cfg)
    per_entry[entry.entry_id] = {"coordinator": coord}
    await coord.async_config_entry_first_refresh()
    return coord


async def _get_coordinator_for_instrument(hass: HomeAssistant, instrument_entry_id: Optional[str]) -> Optional[QuotesCoordinator]:
    """Return existing coordinator for an instrument entry id, if any."""
    if not instrument_entry_id:
        return None
    store = hass.data.setdefault(DOMAIN, {}).setdefault("data_store", {})
    inst = store.get(instrument_entry_id) or {}
    coord: QuotesCoordinator | None = inst.get("coordinator")
    return coord


def _current_price_from_coordinator(coord: Optional[QuotesCoordinator]) -> float:
    if not coord or not coord.data:
        return 0.0
    v = coord.data.get("price")
    try:
        return float(v) if v is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


# ---------- FIFO engine based on transactions ----------

@dataclass
class Lot:
    qty: float
    unit_cost: float
    date: Optional[str] = None


@dataclass
class InvestmentCalc:
    remaining_qty: float
    market_value: float
    realized_pl: float
    dividends_net: float
    fees_other: float
    total_value: float
    open_lots: List[Lot]


def _parse_float_safe(val: Any, default: float = 0.0) -> float:
    try:
        if val is None:
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


def _apply_split(lots: List[Lot], factor: float) -> None:
    if factor <= 0:
        return
    for lot in lots:
        if lot.qty > 0:
            lot.unit_cost = lot.unit_cost / factor
        lot.qty *= factor


def _calc_investment_state(rec: Dict[str, Any], current_price: float) -> InvestmentCalc:
    lots: List[Lot] = []
    realized_pl = 0.0
    dividends_net = 0.0
    fees_other = 0.0

    txs: List[Dict[str, Any]] = list(rec.get("transactions") or [])
    try:
        txs.sort(key=lambda t: str(t.get("date") or ""))
    except Exception:
        pass

    for tx in txs:
        ttype = str(tx.get("type") or "").upper()
        if ttype in ("BUY", "REINVEST"):
            qty = _parse_float_safe(tx.get("qty"))
            price = _parse_float_safe(tx.get("price"))
            fees = _parse_float_safe(tx.get("fees"))
            if qty > 0:
                total_cost = qty * price + fees
                unit_cost = total_cost / qty if qty else 0.0
                lots.append(Lot(qty=qty, unit_cost=unit_cost, date=str(tx.get("date") or "")))

        elif ttype == "SELL":
            sell_qty = _parse_float_safe(tx.get("qty"))
            sell_price = _parse_float_safe(tx.get("price"))
            sell_fees = _parse_float_safe(tx.get("fees"))
            remaining_to_sell = max(0.0, sell_qty)
            proceeds_gross = sell_qty * sell_price
            total_sell_fees = sell_fees
            consumed_cost = 0.0
            while remaining_to_sell > 0 and lots:
                lot = lots[0]
                take = min(lot.qty, remaining_to_sell)
                consumed_cost += take * lot.unit_cost
                lot.qty -= take
                remaining_to_sell -= take
                if lot.qty <= 1e-12:
                    lots.pop(0)
            realized_pl += (proceeds_gross - total_sell_fees) - consumed_cost

        elif ttype == "DIVIDEND":
            gross = _parse_float_safe(tx.get("gross"))
            fees = _parse_float_safe(tx.get("fees"))
            dividends_net += max(0.0, gross - fees)

        elif ttype == "FEE":
            fees_other += _parse_float_safe(tx.get("fees"))

        elif ttype == "SPLIT":
            factor = _parse_float_safe(tx.get("factor"), 0.0)
            if factor <= 0.0:
                num = _parse_float_safe(tx.get("numerator"), 0.0)
                den = _parse_float_safe(tx.get("denominator"), 0.0)
                factor = (num / den) if (num > 0 and den > 0) else 0.0
            if factor > 0.0:
                _apply_split(lots, factor)

    remaining_qty = sum(l.qty for l in lots)
    market_value = remaining_qty * max(0.0, current_price)
    total_value = market_value + realized_pl + dividends_net - fees_other

    return InvestmentCalc(
        remaining_qty=remaining_qty,
        market_value=market_value,
        realized_pl=realized_pl,
        dividends_net=dividends_net,
        fees_other=fees_other,
        total_value=total_value,
        open_lots=lots,
    )


# ---------- Setup ----------

async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    et = entry.data.get(ENTRY_TYPE)

    if et == ENTRY_TYPE_DEPOT:
        async_add_entities([
            DepotMarketValueSensor(hass, entry),
            DepotTotalValueSensor(hass, entry),
        ])

    elif et == ENTRY_TYPE_INSTRUMENT:
        coord = await _ensure_instrument_coordinator(hass, entry)
        async_add_entities([InstrumentPriceSensor(entry, coord)])

    elif et == ENTRY_TYPE_INVESTMENT:
        async_add_entities([
            InvestmentMarketValueSensor(hass, entry),
            InvestmentTotalValueSensor(hass, entry),
        ])


# ---------- Shared helpers ----------

def _investments_of_depot(hass: HomeAssistant, depot_entry_id: str) -> List[ConfigEntry]:
    out: List[ConfigEntry] = []
    for e in hass.config_entries.async_entries(DOMAIN):
        if e.data.get(ENTRY_TYPE) == ENTRY_TYPE_INVESTMENT and e.data.get(CONF_PARENT_ID) == depot_entry_id:
            out.append(e)
    return out


def _preferred_instrument_id(hass: HomeAssistant, investment_entry_id: str) -> Optional[str]:
    store = hass.data.get(DOMAIN, {}).get(DATA_TX_DATA, {})
    rec = store.get(investment_entry_id) or {}
    meta = rec.get("meta") or {}
    return meta.get("instrument_entry_id_preferred")


def _first_matching_instrument_for_isin(hass: HomeAssistant, isin: str) -> Optional[ConfigEntry]:
    isin = (isin or "").upper()
    for e in hass.config_entries.async_entries(DOMAIN):
        if e.data.get(ENTRY_TYPE) == ENTRY_TYPE_INSTRUMENT and (e.data.get(CONF_ISIN) or "").upper() == isin:
            return e
    return None


# ---------- Depot sensors ----------

class _DepotBaseSensor(SensorEntity):
    _attr_has_entity_name = True
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, name_suffix: str, unique_suffix: str) -> None:
        self.hass = hass
        self.entry = entry
        self._depot_name = entry.data.get("name")
        self._currency = entry.data.get(CONF_CURRENCY, "EUR")
        self._attr_name = name_suffix
        self._attr_unique_id = f"{entry.entry_id}_{unique_suffix}"
        self._value: float = 0.0
        self._unsubs: list[Callable[[], None]] = []
        self._price_unsubs: list[Callable[[], None]] = []

    @property
    def native_value(self) -> float | None:
        return round(self._value, 2)

    @property
    def native_unit_of_measurement(self) -> str:
        return self._currency

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, f"depot:{self.entry.entry_id}")},
            name=self._depot_name,
            manufacturer="isin_depot",
            model="Depot",
        )

    async def async_added_to_hass(self) -> None:
        self._unsubs.append(async_dispatcher_connect(self.hass, SIGNAL_INVESTMENT_CHANGED, self._on_investment_changed))
        await self._attach_price_listeners()
        await self._recalc()

    async def async_will_remove_from_hass(self) -> None:
        for u in self._unsubs:
            u()
        self._unsubs.clear()
        for u in self._price_unsubs:
            try:
                u()
            except Exception:
                pass
        self._price_unsubs.clear()

    async def _attach_price_listeners(self) -> None:
        # remove existing listeners
        for u in self._price_unsubs:
            try:
                u()
            except Exception:
                pass
        self._price_unsubs.clear()

        # subscribe to preferred/fallback instrument per investment
        seen: set[str] = set()
        for inv in _investments_of_depot(self.hass, self.entry.entry_id):
            pref_id = _preferred_instrument_id(self.hass, inv.entry_id)
            if pref_id:
                inst_id = pref_id
            else:
                inst = _first_matching_instrument_for_isin(self.hass, inv.data.get("isin") or "")
                inst_id = inst.entry_id if inst else None

            if not inst_id or inst_id in seen:
                continue
            seen.add(inst_id)

            inst_entry = next(
                (e for e in self.hass.config_entries.async_entries(DOMAIN)
                 if e.entry_id == inst_id and e.data.get(ENTRY_TYPE) == ENTRY_TYPE_INSTRUMENT),
                None
            )
            if not inst_entry:
                continue
            coord = await _get_coordinator_for_instrument(self.hass, inst_id)
            if coord is None:
                coord = await _ensure_instrument_coordinator(self.hass, inst_entry)
            unsub = coord.async_add_listener(self._on_price_update)
            self._price_unsubs.append(unsub)

    @callback
    def _on_price_update(self) -> None:
        self.hass.async_create_task(self._recalc())

    @callback
    def _on_investment_changed(self, _changed_id: str) -> None:
        self.hass.async_create_task(self._attach_price_listeners())
        self.hass.async_create_task(self._recalc())

    async def _recalc(self) -> None:
        raise NotImplementedError


class DepotMarketValueSensor(_DepotBaseSensor):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, entry, "Depot Market Value", "depot_market")

    async def _recalc(self) -> None:
        total = 0.0
        tx_data: Dict[str, Any] = self.hass.data[DOMAIN][DATA_TX_DATA]
        for inv in _investments_of_depot(self.hass, self.entry.entry_id):
            rec = tx_data.get(inv.entry_id) or {}
            # pick price from preferred or fallback instrument
            pref_id = _preferred_instrument_id(self.hass, inv.entry_id)
            if pref_id:
                coord = await _get_coordinator_for_instrument(self.hass, pref_id)
            else:
                inst = _first_matching_instrument_for_isin(self.hass, inv.data.get("isin") or "")
                coord = await _get_coordinator_for_instrument(self.hass, inst.entry_id) if inst else None
            price = _current_price_from_coordinator(coord)
            calc = _calc_investment_state(rec, price)
            total += calc.market_value
        self._value = total
        self.async_write_ha_state()


class DepotTotalValueSensor(_DepotBaseSensor):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, entry, "Depot Total Value", "depot_total")

    async def _recalc(self) -> None:
        total = 0.0
        tx_data: Dict[str, Any] = self.hass.data[DOMAIN][DATA_TX_DATA]
        for inv in _investments_of_depot(self.hass, self.entry.entry_id):
            rec = tx_data.get(inv.entry_id) or {}
            pref_id = _preferred_instrument_id(self.hass, inv.entry_id)
            if pref_id:
                coord = await _get_coordinator_for_instrument(self.hass, pref_id)
            else:
                inst = _first_matching_instrument_for_isin(self.hass, inv.data.get("isin") or "")
                coord = await _get_coordinator_for_instrument(self.hass, inst.entry_id) if inst else None
            price = _current_price_from_coordinator(coord)
            calc = _calc_investment_state(rec, price)
            total += calc.total_value
        self._value = total
        self.async_write_ha_state()


# ---------- Instrument sensor ----------

class InstrumentPriceSensor(CoordinatorEntity[QuotesCoordinator], SensorEntity):
    _attr_has_entity_name = False
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, entry: ConfigEntry, coordinator: QuotesCoordinator) -> None:
        super().__init__(coordinator)
        self.entry = entry
        self._isin = entry.data.get(CONF_ISIN)
        self._exchange = entry.data.get(CONF_EXCHANGE_CODE)
        self._currency_sign = entry.data.get(CONF_CURRENCY_SIGN)
        self._attr_name = f"{self._isin} ({self._exchange}) Price"
        self._attr_unique_id = f"{entry.entry_id}_instrument_price"

    @property
    def native_value(self) -> float | None:
        v = (self.coordinator.data or {}).get("price")
        try:
            return float(v) if v is not None else None
        except (TypeError, ValueError):
            return None

    @property
    def native_unit_of_measurement(self) -> str | None:
        return self._currency_sign or (self.coordinator.data or {}).get("currencySign")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        d = self.coordinator.data or {}
        return {
            "isin": d.get("isin") or self._isin,
            "exchange": d.get("exchangeCode") or self._exchange,
            "currency": d.get("currencySign") or self._currency_sign,
            "name": d.get("name"),
            "priceChangeDate": d.get("priceChangeDate"),
            "changePercent": d.get("changePercent"),
            "changeAbsolute": d.get("changeAbsolute"),
        }

    @property
    def device_info(self) -> DeviceInfo:
        # Group all instruments under one virtual device
        return DeviceInfo(
            identifiers={(DOMAIN, INSTRUMENT_HUB_DEVICE_ID)},
            name=INSTRUMENT_HUB_DEVICE_NAME,
            manufacturer="isin_depot",
            model="Instrument Hub",
        )


# ---------- Investment sensors ----------

class _InvestmentBaseSensor(SensorEntity):
    _attr_has_entity_name = False
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, name_suffix: str, unique_suffix: str) -> None:
        self.hass = hass
        self.entry = entry
        self._isin = entry.data.get("isin")

        # depot currency (no FX conversion yet)
        self._depot_currency = "EUR"
        parent_id = entry.data.get(CONF_PARENT_ID)
        if parent_id:
            for e in self.hass.config_entries.async_entries(DOMAIN):
                if e.entry_id == parent_id and e.data.get(ENTRY_TYPE) == ENTRY_TYPE_DEPOT:
                    self._depot_currency = e.data.get(CONF_CURRENCY, "EUR")
                    break

        self._attr_name = f"{self._isin} {name_suffix}"
        self._attr_unique_id = f"{entry.entry_id}_{unique_suffix}"
        self._value: float = 0.0
        self._unsubs: list[Callable[[], None]] = []
        self._price_unsub: Optional[Callable[[], None]] = None

    @property
    def native_value(self) -> float:
        return round(self._value, 2)

    @property
    def native_unit_of_measurement(self) -> str:
        return self._depot_currency

    @property
    def device_info(self) -> DeviceInfo:
        parent_id = self.entry.data.get(CONF_PARENT_ID)
        return DeviceInfo(
            identifiers={(DOMAIN, f"depot:{parent_id}")} if parent_id else {(DOMAIN, "depot:unknown")},
            manufacturer="isin_depot",
            model="Depot",
        )

    async def async_added_to_hass(self) -> None:
        self._unsubs.append(async_dispatcher_connect(self.hass, SIGNAL_INVESTMENT_CHANGED, self._on_investment_changed))

        # subscribe to preferred or fallback instrument
        store = self.hass.data[DOMAIN][DATA_TX_DATA]
        rec = store.get(self.entry.entry_id) or {}
        meta = rec.get("meta") or {}
        pref_id = meta.get("instrument_entry_id_preferred")
        if pref_id:
            inst_entry = self.hass.config_entries.async_get_entry(pref_id)
        else:
            inst_entry = _first_matching_instrument_for_isin(self.hass, self._isin)

        if inst_entry:
            coord = await _get_coordinator_for_instrument(self.hass, inst_entry.entry_id)
            if coord is None:
                coord = await _ensure_instrument_coordinator(self.hass, inst_entry)
            self._price_unsub = coord.async_add_listener(self._on_price_update)

        await self._recalc()

    async def async_will_remove_from_hass(self) -> None:
        for u in self._unsubs:
            u()
        self._unsubs.clear()
        if self._price_unsub:
            try:
                self._price_unsub()
            except Exception:
                pass
            self._price_unsub = None

    @callback
    def _on_investment_changed(self, changed_investment_id: str) -> None:
        if changed_investment_id == self.entry.entry_id:
            self.hass.async_create_task(self._recalc())

    @callback
    def _on_price_update(self) -> None:
        self.hass.async_create_task(self._recalc())

    async def _recalc(self) -> None:
        raise NotImplementedError


class InvestmentMarketValueSensor(_InvestmentBaseSensor):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, entry, "Market Value", "inv_market")

    async def _recalc(self) -> None:
        tx_data: Dict[str, Any] = self.hass.data[DOMAIN][DATA_TX_DATA]
        rec = tx_data.get(self.entry.entry_id) or {}
        # preferred coordinator
        pref_id = _preferred_instrument_id(self.hass, self.entry.entry_id)
        if pref_id:
            coord = await _get_coordinator_for_instrument(self.hass, pref_id)
        else:
            inst = _first_matching_instrument_for_isin(self.hass, self._isin or "")
            coord = await _get_coordinator_for_instrument(self.hass, inst.entry_id) if inst else None
        price = _current_price_from_coordinator(coord)
        calc = _calc_investment_state(rec, price)
        self._value = calc.market_value
        self._attr_extra_state_attributes = {
            "remaining_qty": round(calc.remaining_qty, 6),
            "price": price,
            "isin": self._isin,
            "preferred_instrument": pref_id,
        }
        self.async_write_ha_state()


class InvestmentTotalValueSensor(_InvestmentBaseSensor):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, entry, "Total Value", "inv_total")

    async def _recalc(self) -> None:
        tx_data: Dict[str, Any] = self.hass.data[DOMAIN][DATA_TX_DATA]
        rec = tx_data.get(self.entry.entry_id) or {}
        pref_id = _preferred_instrument_id(self.hass, self.entry.entry_id)
        if pref_id:
            coord = await _get_coordinator_for_instrument(self.hass, pref_id)
        else:
            inst = _first_matching_instrument_for_isin(self.hass, self._isin or "")
            coord = await _get_coordinator_for_instrument(self.hass, inst.entry_id) if inst else None
        price = _current_price_from_coordinator(coord)
        calc = _calc_investment_state(rec, price)
        self._value = calc.total_value
        self._attr_extra_state_attributes = {
            "market_value": round(calc.market_value, 2),
            "realized_pl": round(calc.realized_pl, 2),
            "dividends_net": round(calc.dividends_net, 2),
            "fees_other": round(calc.fees_other, 2),
            "remaining_qty": round(calc.remaining_qty, 6),
            "price": price,
            "isin": self._isin,
            "preferred_instrument": pref_id,
        }
        self.async_write_ha_state()
