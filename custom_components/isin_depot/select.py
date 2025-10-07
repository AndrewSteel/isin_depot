from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import DATA_TX_DATA, DATA_TX_STORE, SIGNAL_INVESTMENT_CHANGED
from .const import (
    CONF_CURRENCY_SIGN,
    CONF_EXCHANGE_CODE,
    CONF_ISIN,
    CONF_PARENT_ID,
    DOMAIN,
    ENTRY_TYPE,
    ENTRY_TYPE_INSTRUMENT,
    ENTRY_TYPE_INVESTMENT,
)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Create one config Select per investment to choose preferred price source."""
    if entry.data.get(ENTRY_TYPE) != ENTRY_TYPE_INVESTMENT:
        return
    async_add_entities([PreferredSourceSelect(hass, entry)])


def _matching_instruments(hass: HomeAssistant, isin: str) -> list[ConfigEntry]:
    """Return all instrument entries that match the given ISIN."""
    out: list[ConfigEntry] = []
    isin_u = (isin or "").upper()
    for e in hass.config_entries.async_entries(DOMAIN):
        if e.data.get(ENTRY_TYPE) == ENTRY_TYPE_INSTRUMENT:
            if (e.data.get(CONF_ISIN) or "").upper() == isin_u:
                out.append(e)
    return out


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

        # device assignment: same Depot-Gerät wie die Investment-Sensoren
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

    # ---------- dynamic label/id mapping ----------

    def _label_for_instrument(self, e: ConfigEntry) -> str:
        """Readable label for an instrument entry."""
        isin = e.data.get(CONF_ISIN) or "—"
        ex = e.data.get(CONF_EXCHANGE_CODE) or "—"
        cur = e.data.get(CONF_CURRENCY_SIGN) or "—"
        return f"{isin} · {ex} · {cur}"

    def _build_maps(self) -> tuple[list[str], dict[str, str], dict[str, str]]:
        """
        Build dynamic maps:
          - labels: list[str]
          - id_by_label: label -> entry_id
          - label_by_id: entry_id -> label
        """
        labels: list[str] = []
        id_by_label: dict[str, str] = {}
        label_by_id: dict[str, str] = {}

        for inst in _matching_instruments(self.hass, self._isin):
            lab = self._label_for_instrument(inst)
            labels.append(lab)
            id_by_label[lab] = inst.entry_id
            label_by_id[inst.entry_id] = lab

        labels.sort(key=lambda s: s.lower())
        return labels, id_by_label, label_by_id

    # ---------- SelectEntity required props (dynamic) ----------

    @property
    def options(self) -> list[str]:
        """Return user-visible labels dynamically (reflects newly added instruments immediately)."""
        labels, _, _ = self._build_maps()
        return labels

    @property
    def current_option(self) -> str | None:
        """Return the current label (mapped from stored preferred id), built dynamically."""
        _, _, label_by_id = self._build_maps()
        store = self.hass.data.get(DOMAIN, {}).get(DATA_TX_DATA, {})
        rec = store.get(self.entry.entry_id) or {}
        meta = rec.get("meta") or {}
        pref_id = meta.get("instrument_entry_id_preferred")
        return label_by_id.get(pref_id) if pref_id else None

    async def async_select_option(self, option: str) -> None:
        """User selected a label; map it to id and persist."""
        _, id_by_label, _ = self._build_maps()
        inst_id = id_by_label.get(option)
        if not inst_id:
            return  # unknown label (can happen if instruments changed mid-click)

        # Update storage
        store = self.hass.data[DOMAIN][DATA_TX_DATA]
        rec = store.get(self.entry.entry_id) or {}
        meta = rec.setdefault("meta", {})
        meta["instrument_entry_id_preferred"] = inst_id
        await self.hass.data[DOMAIN][DATA_TX_STORE].async_save(store)

        # Notify sensors
        from homeassistant.helpers.dispatcher import async_dispatcher_send

        async_dispatcher_send(self.hass, SIGNAL_INVESTMENT_CHANGED, self.entry.entry_id)

        # Update ourselves
        self.async_write_ha_state()

    # ---------- lifecycle ----------

    async def async_added_to_hass(self) -> None:
        @callback
        def _on_changed(_changed_id: str) -> None:
            # transactions or preferred changed; refresh UI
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
