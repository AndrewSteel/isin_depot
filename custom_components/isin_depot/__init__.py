from __future__ import annotations

import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform

from .const import (
    DATA_ENTRIES,
    DATA_ENTITIES,
    DATA_DEPOT_INVESTMENTS,
    DATA_STORE,
    DOMAIN,
    ENTRY_TYPE,
    ENTRY_TYPE_DEPOT,
    ENTRY_TYPE_INSTRUMENT,
    ENTRY_TYPE_INVESTMENT,
)
from .coordinator import QuotesCoordinator

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up isin_depot from a config entry."""
    hass.data.setdefault(DOMAIN, {})
    store = hass.data[DOMAIN]
    entries = store.setdefault(DATA_ENTRIES, {})
    entities = store.setdefault(DATA_ENTITIES, {"depot": {}, "instrument": {}, "investment": {}})
    depot_investments = store.setdefault(DATA_DEPOT_INVESTMENTS, {})  # depot -> set(investment ids)
    per_entry = store.setdefault(DATA_STORE, {})  # per entry dict

    entries[entry.entry_id] = entry

    et = entry.data.get(ENTRY_TYPE)
    if et == ENTRY_TYPE_DEPOT:
        depot_investments.setdefault(entry.entry_id, set())

    elif et == ENTRY_TYPE_INSTRUMENT:
        # create a coordinator for this instrument (ISIN+exchange)
        cfg = {**entry.data, **entry.options}
        coord = QuotesCoordinator(hass, cfg)
        per_entry[entry.entry_id] = {"coordinator": coord}
        await coord.async_config_entry_first_refresh()

    elif et == ENTRY_TYPE_INVESTMENT:
        parent = entry.data.get("parent_id")
        if parent:
            depot_investments.setdefault(parent, set()).add(entry.entry_id)

    # forward to platforms
    await hass.config_entries.async_forward_entry_setups(entry, [Platform.SENSOR])
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    store = hass.data.get(DOMAIN, {})
    ok = await hass.config_entries.async_unload_platforms(entry, [Platform.SENSOR])
    if ok:
        # cleanup registries
        entries = store.get(DATA_ENTRIES, {})
        entities = store.get(DATA_ENTITIES, {})
        depot_investments = store.get(DATA_DEPOT_INVESTMENTS, {})
        per_entry = store.get(DATA_STORE, {})

        et = entry.data.get(ENTRY_TYPE)
        if et == ENTRY_TYPE_DEPOT:
            depot_investments.pop(entry.entry_id, None)
        elif et == ENTRY_TYPE_INVESTMENT:
            parent = entry.data.get("parent_id")
            if parent and parent in depot_investments:
                depot_investments[parent].discard(entry.entry_id)

        entries.pop(entry.entry_id, None)
        per_entry.pop(entry.entry_id, None)
        for bucket in ("depot", "instrument", "investment"):
            entities.get(bucket, {}).pop(entry.entry_id, None)

    return ok
