from __future__ import annotations

import logging
from typing import Any, Callable, Optional

from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.core import HomeAssistant, callback
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    CONF_CURRENCY,
    CONF_CURRENCY_SIGN,
    CONF_EXCHANGE_CODE,
    CONF_INSTRUMENT_ENTRY_ID,
    CONF_ISIN,
    CONF_NAME,
    CONF_PARENT_ID,
    CONF_QTY,
    CONF_BUY_DATE,
    CONF_BUY_PRICE,
    CONF_FEES,
    DATA_ENTITIES,
    DATA_ENTRIES,
    DATA_DEPOT_INVESTMENTS,
    DATA_STORE,
    DOMAIN,
    ENTRY_TYPE,
    ENTRY_TYPE_DEPOT,
    ENTRY_TYPE_INSTRUMENT,
    ENTRY_TYPE_INVESTMENT,
    SIGNAL_INSTRUMENTS_CHANGED,
)
from .coordinator import QuotesCoordinator

_LOGGER = logging.getLogger(__name__)

INSTRUMENTS_DEVICE_IDENTIFIERS = (DOMAIN, "instruments_hub")  # single logical device for all instruments


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    et = entry.data.get(ENTRY_TYPE)

    if et == ENTRY_TYPE_DEPOT:
        ent = DepotTotalValueSensor(hass, entry)
        async_add_entities([ent])
        hass.data[DOMAIN][DATA_ENTITIES]["depot"][entry.entry_id] = ent

    elif et == ENTRY_TYPE_INSTRUMENT:
        store = hass.data[DOMAIN][DATA_STORE].get(entry.entry_id) or {}
        coord: QuotesCoordinator = store.get("coordinator")
        price = InstrumentPriceSensor(entry, coord)
        async_add_entities([price])
        hass.data[DOMAIN][DATA_ENTITIES]["instrument"][entry.entry_id] = price

    elif et == ENTRY_TYPE_INVESTMENT:
        ent = InvestmentValueSensor(hass, entry)
        async_add_entities([ent])
        hass.data[DOMAIN][DATA_ENTITIES]["investment"][entry.entry_id] = ent


# ---------------- Depot ---------------- #
class DepotTotalValueSensor(SensorEntity):
    _attr_has_entity_name = True
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self._depot_name = entry.data.get(CONF_NAME)
        self._currency = entry.data.get(CONF_CURRENCY, "EUR")
        self._attr_name = "Depot Value Total"
        self._attr_unique_id = f"{entry.entry_id}_depot_total"
        self._value: float = 0.0
        self._unsub: list[Callable] = []

    @property
    def native_value(self) -> float:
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
        self._unsub.append(async_dispatcher_connect(self.hass, SIGNAL_INSTRUMENTS_CHANGED, self._signal_update))
        await self._recalculate()  # initial sum

    async def async_will_remove_from_hass(self) -> None:
        for u in self._unsub:
            u()
        self._unsub.clear()

    @callback
    def _signal_update(self, changed_id: Optional[str] = None) -> None:
        # Only recompute if our depot or one of its investments changed
        if changed_id and changed_id != self.entry.entry_id and changed_id not in self._investment_ids():
            return
        self.hass.async_create_task(self._recalculate())

    def _investment_ids(self) -> set[str]:
        return set(self.hass.data[DOMAIN][DATA_DEPOT_INVESTMENTS].get(self.entry.entry_id, set()))

    async def _recalculate(self) -> None:
        total = 0.0
        inv_entities = self.hass.data[DOMAIN][DATA_ENTITIES]["investment"]
        for inv_id in self._investment_ids():
            ent = inv_entities.get(inv_id)
            if ent is not None and ent.native_value is not None:
                try:
                    total += float(ent.native_value)
                except (ValueError, TypeError):
                    continue
        self._value = total
        self.async_write_ha_state()


# ---------------- Instrument ---------------- #
class InstrumentPriceSensor(CoordinatorEntity[QuotesCoordinator], SensorEntity):
    """Price of (ISIN, exchange)."""

    _attr_has_entity_name = False
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, entry: ConfigEntry, coordinator: QuotesCoordinator) -> None:
        super().__init__(coordinator)
        self.entry = entry
        self._isin = entry.data.get(CONF_ISIN)
        self._exchange = entry.data.get(CONF_EXCHANGE_CODE)
        self._currency_sign = entry.data.get(CONF_CURRENCY_SIGN)
        self._attr_name = f"{self._isin} ISIN Price Value"
        self._attr_unique_id = f"{entry.entry_id}_instrument_value"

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
        # Group ALL instruments under one logical device for cleaner Integrations page
        return DeviceInfo(
            identifiers={INSTRUMENTS_DEVICE_IDENTIFIERS},
            name="Instrumente",
            manufacturer="isin_depot",
            model="Instruments Hub",
        )


# ---------------- Investment ---------------- #
class InvestmentValueSensor(SensorEntity):
    """Value of a position; recomputes on instrument updates."""

    _attr_has_entity_name = False
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self._instrument_entry_id = entry.data.get(CONF_INSTRUMENT_ENTRY_ID)
        self._isin = entry.data.get(CONF_ISIN)
        self._qty = float(entry.data.get(CONF_QTY, 0.0))
        self._buy_price = float(entry.data.get(CONF_BUY_PRICE, 0.0))
        self._fees = float(entry.data.get(CONF_FEES, 0.0))
        self._buy_date = entry.data.get(CONF_BUY_DATE)
        parent_entry = self.hass.data[DOMAIN][DATA_ENTRIES].get(entry.data.get(CONF_PARENT_ID))
        self._depot_currency = (parent_entry.data.get(CONF_CURRENCY) if parent_entry else None) or "EUR"
        self._attr_name = f"{self._isin} @ {self._qty}"
        self._attr_unique_id = f"{entry.entry_id}_investment_value"
        self._value: float = 0.0
        self._unsubs: list[Callable] = []

    @property
    def native_value(self) -> float:
        return round(self._value, 2)

    @property
    def native_unit_of_measurement(self) -> str:
        # NOTE: no currency conversion yet; shown in depot currency
        return self._depot_currency

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "isin": self._isin,
            "instrument_entry_id": self._instrument_entry_id,
            "quantity": self._qty,
            "buy_price": self._buy_price,
            "fees": self._fees,
            "buy_date": self._buy_date,
            "cost_basis": round(self._qty * self._buy_price + self._fees, 2),
        }

    @property
    def device_info(self) -> DeviceInfo:
        parent_id = self.entry.data.get(CONF_PARENT_ID)
        return DeviceInfo(
            identifiers={(DOMAIN, f"depot:{parent_id}")} if parent_id else {(DOMAIN, "depot:unknown")},
            manufacturer="isin_depot",
            model="Depot",
        )

    async def async_added_to_hass(self) -> None:
        # Subscribe to the instrument's coordinator, so we recompute on updates
        inst_store = self.hass.data[DOMAIN][DATA_STORE].get(self._instrument_entry_id) or {}
        coord: QuotesCoordinator | None = inst_store.get("coordinator")
        if coord:
            self._unsubs.append(coord.async_add_listener(self._on_instrument_update))
        await self._recalculate()

    async def async_will_remove_from_hass(self) -> None:
        for u in self._unsubs:
            u()
        self._unsubs.clear()

    @callback
    def _on_instrument_update(self) -> None:
        # Coordinator has new data -> recompute
        self.hass.async_create_task(self._recalculate())

    def _current_instrument_price(self) -> float:
        price = 0.0
        # Prefer coordinator data
        inst_store = self.hass.data[DOMAIN][DATA_STORE].get(self._instrument_entry_id) or {}
        coord: QuotesCoordinator | None = inst_store.get("coordinator")
        if coord and coord.data and coord.data.get("price") is not None:
            try:
                return float(coord.data["price"])
            except (TypeError, ValueError):
                pass
        # Fallback to instrument entity native_value (if any)
        ent = self.hass.data[DOMAIN][DATA_ENTITIES]["instrument"].get(self._instrument_entry_id)
        if ent and ent.native_value is not None:
            try:
                price = float(ent.native_value)
            except (TypeError, ValueError):
                price = 0.0
        return price

    async def _recalculate(self) -> None:
        price = self._current_instrument_price()
        self._value = float(self._qty) * float(price)
        self.async_write_ha_state()
        # Notify depot totals that one of its investments changed
        parent_id = self.entry.data.get(CONF_PARENT_ID)
        if parent_id:
            # changed_id = this investment id; depot listens on this signal
            from homeassistant.helpers.dispatcher import async_dispatcher_send
            async_dispatcher_send(self.hass, SIGNAL_INSTRUMENTS_CHANGED, self.entry.entry_id)
