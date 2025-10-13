from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

# ⚠️ Korrektur: Konstanten bitte aus .const importieren
from .const import (
    CONF_CURRENCY_NAME,
    CONF_CURRENCY_SIGN,
    CONF_EXCHANGE_CODE,
    CONF_EXCHANGE_NAME,
    CONF_ISIN,
    CONF_PARENT_ID,
    CONF_UPDATE_INTERVAL,
    DATA_TX_DATA,
    DATA_TX_STORE,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    ENTRY_TYPE,
    ENTRY_TYPE_INSTRUMENT,
    ENTRY_TYPE_INVESTMENT,
    SIGNAL_INVESTMENT_CHANGED,
)
from .coordinator import get_coordinator_for_instrument

_LOGGER = logging.getLogger(__name__)

_DEFAULT_INTERVALS = [5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600]


def _dbg(prefix: str, entry: ConfigEntry, **kw: Any) -> None:
    """Uniform debug line to trace sources and values used by the selects."""
    if not _LOGGER.isEnabledFor(logging.DEBUG):
        return
    try:
        payload = {k: v for k, v in kw.items()}
        _LOGGER.debug(
            "isin_depot.select [%s] entry_id=%s title=%s payload=%s",
            prefix,
            entry.entry_id,
            entry.title,
            payload,
        )
    except Exception:
        # best-effort: don't break UI due to logging
        pass


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Create select entities for investments and instruments."""
    etype = entry.data.get(ENTRY_TYPE)
    entities: list[SelectEntity] = []

    _dbg("setup_entry", entry, entry_type=etype)

    if etype == ENTRY_TYPE_INVESTMENT:
        entities.append(PreferredSourceSelect(hass, entry))

    if etype == ENTRY_TYPE_INSTRUMENT:
        isin = entry.data.get(CONF_ISIN)
        device_info = DeviceInfo(
            identifiers={(DOMAIN, f"instrument:{entry.entry_id}")},
            manufacturer="isin_depot",
            model="Instrument",
            name=isin,
        )
        entities.append(InstrumentExchangeSelect(hass, entry, device_info))
        entities.append(InstrumentCurrencySelect(hass, entry, device_info))
        entities.append(InstrumentIntervalSelect(hass, entry, device_info))

    if entities:
        async_add_entities(entities)


# ---------- helpers ----------


def _matching_instruments(hass: HomeAssistant, isin: str) -> list[ConfigEntry]:
    out: list[ConfigEntry] = []
    isin_u = (isin or "").upper()
    for e in hass.config_entries.async_entries(DOMAIN):
        if e.data.get(ENTRY_TYPE) == ENTRY_TYPE_INSTRUMENT:
            if (e.data.get(CONF_ISIN) or "").upper() == isin_u:
                out.append(e)
    return out


# ---------- Investment: Preferred source ----------


class PreferredSourceSelect(SelectEntity):
    """Config select to change preferred instrument for an investment."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_has_entity_name = False

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self._isin = entry.data.get("isin") or ""
        self._unsub: callable | None = None

        self._attr_name = f"{self._isin} Preferred price source"
        self._attr_unique_id = f"{entry.entry_id}_preferred_source"

        parent_id = entry.data.get(CONF_PARENT_ID)
        self._device_info = DeviceInfo(
            identifiers={(DOMAIN, f"depot:{parent_id}")}
            if parent_id
            else {(DOMAIN, "depot:unknown")},
            manufacturer="isin_depot",
            model="Depot",
        )

    @property
    def device_info(self) -> DeviceInfo:
        return self._device_info

    def _label_for_instrument(self, e: ConfigEntry) -> str:
        isin = e.data.get(CONF_ISIN) or "—"
        ex = e.data.get(CONF_EXCHANGE_CODE) or "—"
        cur = e.data.get(CONF_CURRENCY_SIGN) or "—"
        return f"{isin} · {ex} · {cur}"

    def _build_maps(self) -> tuple[list[str], dict[str, str], dict[str, str]]:
        labels: list[str] = []
        id_by_label: dict[str, str] = {}
        label_by_id: dict[str, str] = {}

        for inst in _matching_instruments(self.hass, self._isin):
            lab = self._label_for_instrument(inst)
            labels.append(lab)
            id_by_label[lab] = inst.entry_id
            label_by_id[inst.entry_id] = lab

        labels.sort(key=lambda s: s.lower())
        _dbg(
            "pref_source_maps",
            self.entry,
            labels=labels,
            id_by_label=id_by_label,
            label_by_id=label_by_id,
        )
        return labels, id_by_label, label_by_id

    @property
    def options(self) -> list[str]:
        labels, _, _ = self._build_maps()
        _dbg("pref_source_options", self.entry, options=labels)
        return labels

    @property
    def current_option(self) -> str | None:
        _, _, label_by_id = self._build_maps()
        store = self.hass.data.get(DOMAIN, {}).get(DATA_TX_DATA, {})
        rec = store.get(self.entry.entry_id) or {}
        meta = rec.get("meta") or {}
        pref_id = meta.get("instrument_entry_id_preferred")
        cur = label_by_id.get(pref_id) if pref_id else None
        _dbg("pref_source_current", self.entry, data_meta=meta, current_option=cur)
        return cur

    async def async_select_option(self, option: str) -> None:
        _, id_by_label, _ = self._build_maps()
        inst_id = id_by_label.get(option)
        _dbg(
            "pref_source_select_option",
            self.entry,
            selected_label=option,
            resolved_inst_id=inst_id,
        )
        if not inst_id:
            return

        # Update storage
        store_data = self.hass.data[DOMAIN][DATA_TX_DATA]
        rec = store_data.get(self.entry.entry_id) or {}
        meta = rec.setdefault("meta", {})
        meta["instrument_entry_id_preferred"] = inst_id
        _dbg("pref_source_write", self.entry, new_meta=meta)
        await self.hass.data[DOMAIN][DATA_TX_STORE].async_save(store_data)

        # Notify + refresh UI
        from homeassistant.helpers.dispatcher import async_dispatcher_send

        async_dispatcher_send(self.hass, SIGNAL_INVESTMENT_CHANGED, self.entry.entry_id)
        self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        @callback
        def _on_changed(_changed_id: str) -> None:
            _dbg("pref_source_signal", self.entry, changed_id=_changed_id)
            self.async_write_ha_state()

        self._unsub = async_dispatcher_connect(
            self.hass, SIGNAL_INVESTMENT_CHANGED, _on_changed
        )

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub:
            try:
                self._unsub()
            except Exception:
                pass
            self._unsub = None


# ---------- Instrument base ----------


class _InstrumentBaseSelect(SelectEntity):
    """Common base for instrument selects (writes to ConfigEntry and refreshes)."""

    _attr_should_poll = False
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, hass, entry, device_info: DeviceInfo) -> None:
        self.hass = hass
        self.entry = entry
        self._device_info = device_info

    @property
    def device_info(self) -> DeviceInfo:
        return self._device_info

    def _coord(self):
        c = (
            self.hass.data.get(DOMAIN, {})
            .get("coordinators", {})
            .get(f"instrument:{self.entry.entry_id}")
        )
        return c

    def _coord_data(self) -> dict:
        c = self._coord()
        data = getattr(c, "data", {}) or {}
        _dbg(
            "coord_data",
            self.entry,
            coord_present=bool(c),
            data_keys=list(data.keys()),
            items_len=len(data.get("items") or []),
        )
        return data

    async def _refresh_now(self) -> None:
        _dbg("refresh_now_start", self.entry)
        coord = await get_coordinator_for_instrument(self.hass, self.entry.entry_id)
        if coord:
            await coord.async_request_refresh()
        self.async_write_ha_state()
        _dbg("refresh_now_done", self.entry)


# ---------- Instrument: Exchange ----------


class InstrumentExchangeSelect(_InstrumentBaseSelect):
    """Select the active exchange (code) for this instrument."""

    def __init__(self, hass, entry, device_info) -> None:
        super().__init__(hass, entry, device_info)
        self._attr_name = "Selected exchange"
        self._attr_icon = "mdi:storefront"
        self._attr_unique_id = f"{entry.entry_id}_sel_exchange"

    @property
    def current_option(self) -> str | None:
        code = self.entry.data.get(CONF_EXCHANGE_CODE)
        name = self.entry.data.get(CONF_EXCHANGE_NAME)
        cur = f"{code} ({name})" if code and name else code
        _dbg(
            "ex_current_option",
            self.entry,
            entry_data=dict(self.entry.data),
            current_option=cur,
        )
        return cur

    @property
    def options(self) -> list[str]:
        data = self._coord_data()
        items = data.get("items") or []
        opts: list[str] = []
        seen = set()
        for it in items:
            code = str(it.get("exchangeCode") or "")
            name = str(it.get("exchangeName") or code)
            if not code:
                continue
            label = f"{code} ({name})"
            if label not in seen:
                opts.append(label)
                seen.add(label)

        cur = self.current_option
        if cur and cur not in opts:
            opts.append(cur)

        opts_sorted = sorted(opts, key=lambda s: s.lower())
        _dbg("ex_options", self.entry, coord_items=items, built_options=opts_sorted)
        return opts_sorted

    async def async_select_option(self, option: str) -> None:
        code = option.split(" ", 1)[0].strip()
        name = (
            option[option.find("(") + 1 : option.rfind(")")]
            if "(" in option and ")" in option
            else code
        )

        new_data = dict(self.entry.data)
        new_data[CONF_EXCHANGE_CODE] = code
        new_data[CONF_EXCHANGE_NAME] = name
        _dbg("ex_write_entry_data", self.entry, write_data=new_data)

        self.hass.config_entries.async_update_entry(self.entry, data=new_data)
        await self._refresh_now()


# ---------- Instrument: Currency ----------


class InstrumentCurrencySelect(_InstrumentBaseSelect):
    """Select the active currency (sign) for this instrument."""

    def __init__(self, hass, entry, device_info) -> None:
        super().__init__(hass, entry, device_info)
        self._attr_name = "Selected currency"
        self._attr_icon = "mdi:currency-usd"
        self._attr_unique_id = f"{entry.entry_id}_sel_currency"

    @property
    def current_option(self) -> str | None:
        sign = self.entry.data.get(CONF_CURRENCY_SIGN)
        name = self.entry.data.get(CONF_CURRENCY_NAME)
        cur = f"{sign} ({name})" if sign and name else sign
        _dbg(
            "ccy_current_option",
            self.entry,
            entry_data=dict(self.entry.data),
            current_option=cur,
        )
        return cur

    @property
    def options(self) -> list[str]:
        data = self._coord_data()
        items = data.get("items") or []
        opts: list[str] = []
        seen = set()
        for it in items:
            sign = str(it.get("currencySign") or it.get("currencyIsoCode") or "")
            name = str(it.get("currencyName") or sign)
            if not sign:
                continue
            label = f"{sign} ({name})"
            if label not in seen:
                opts.append(label)
                seen.add(label)

        cur = self.current_option
        if cur and cur not in opts:
            opts.append(cur)

        opts_sorted = sorted(opts, key=lambda s: s.lower())
        _dbg("ccy_options", self.entry, coord_items=items, built_options=opts_sorted)
        return opts_sorted

    async def async_select_option(self, option: str) -> None:
        sign = option.split(" ", 1)[0].strip()
        name = (
            option[option.find("(") + 1 : option.rfind(")")]
            if "(" in option and ")" in option
            else sign
        )

        new_data = dict(self.entry.data)
        new_data[CONF_CURRENCY_SIGN] = sign
        new_data[CONF_CURRENCY_NAME] = name
        _dbg("ccy_write_entry_data", self.entry, write_data=new_data)

        self.hass.config_entries.async_update_entry(self.entry, data=new_data)
        await self._refresh_now()


# ---------- Instrument: Update interval ----------


class InstrumentIntervalSelect(_InstrumentBaseSelect):
    """Select polling interval (seconds) for this instrument."""

    def __init__(self, hass, entry, device_info) -> None:
        super().__init__(hass, entry, device_info)
        self._attr_name = "Update interval"
        self._attr_icon = "mdi:timer-outline"
        self._attr_unique_id = f"{entry.entry_id}_sel_interval"

    @property
    def options(self) -> list[str]:
        opts = list(_DEFAULT_INTERVALS)
        cur = self.current_option
        if cur:
            try:
                cur_int = int(str(cur))
                if cur_int not in opts:
                    opts.append(cur_int)
            except Exception:
                pass
        out = [str(x) for x in sorted(set(opts))]
        _dbg(
            "int_options",
            self.entry,
            entry_data=dict(self.entry.data),
            entry_options=dict(self.entry.options),
            built_options=out,
        )
        return out

    @property
    def current_option(self) -> str | None:
        if CONF_UPDATE_INTERVAL in self.entry.data:
            cur = str(self.entry.data.get(CONF_UPDATE_INTERVAL))
            _dbg(
                "int_current_from_data",
                self.entry,
                data=dict(self.entry.data),
                current_option=cur,
            )
            return cur
        cur = str(self.entry.options.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL))
        _dbg(
            "int_current_from_options",
            self.entry,
            options=dict(self.entry.options),
            current_option=cur,
        )
        return cur

    async def async_select_option(self, option: str) -> None:
        seconds = int(option)

        new_data = dict(self.entry.data)
        new_data[CONF_UPDATE_INTERVAL] = seconds
        new_options = dict(self.entry.options)
        new_options[CONF_UPDATE_INTERVAL] = seconds

        _dbg(
            "int_write_both", self.entry, write_data=new_data, write_options=new_options
        )

        self.hass.config_entries.async_update_entry(
            self.entry, data=new_data, options=new_options
        )
        await self._refresh_now()
