from __future__ import annotations

import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .const import (
    DATA_TX_STORE,
    DOMAIN,
    ENTRY_TYPE,
    ENTRY_TYPE_INVESTMENT,
)
from .helpers_storage import DepotStore

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.SELECT]


async def _ensure_storage_ready(hass: HomeAssistant) -> DepotStore:
    """Create/load our persistent transaction store and cache it in hass.data."""
    if DOMAIN not in hass.data:
        hass.data[DOMAIN] = {}
    if DATA_TX_STORE not in hass.data[DOMAIN]:
        store = DepotStore(hass)
        await store.async_load()
        hass.data[DOMAIN][DATA_TX_STORE] = store
        _LOGGER.debug(
            "isin_depot: storage loaded with %d investment records",
            len(store._data or {}),
        )
    return hass.data[DOMAIN][DATA_TX_STORE]


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Set up the integration from YAML (no YAML expected; just ensure storage)."""
    await _ensure_storage_ready(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up isin_depot from a config entry."""
    await _ensure_storage_ready(hass)

    # keep a simple coordinator registry bucket if not present
    hass.data[DOMAIN].setdefault("coordinators", {})

    # Register services once (on first loaded entry)
    if not hass.data[DOMAIN].get("__services_registered__"):
        from .services import async_setup_services  # local import to avoid circulars

        await async_setup_services(hass)
        hass.data[DOMAIN]["__services_registered__"] = True
        _LOGGER.debug("isin_depot: services registered")

    # Forward platforms: we need sensors AND selects
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    _LOGGER.debug("isin_depot: entry setup done for %s", entry.entry_id)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    _LOGGER.debug("isin_depot: unload_entry %s -> %s", entry.entry_id, unload_ok)
    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """
    Called when a ConfigEntry is removed from HA (GUI or service).
    If it is an INVESTMENT, also purge its transactions from our storage.
    """
    try:
        if entry.data.get(ENTRY_TYPE) == ENTRY_TYPE_INVESTMENT:
            store: DepotStore = await _ensure_storage_ready(hass)
            if store.get_raw(entry.entry_id) is not None:
                # Purge and save to keep .storage/isin_depot.transactions tidy
                store.clear_investment(entry.entry_id)
                await store.async_save()
                _LOGGER.debug(
                    "isin_depot: purged storage for investment %s during remove_entry",
                    entry.entry_id,
                )
    except Exception as exc:
        _LOGGER.exception("isin_depot: error purging storage on remove_entry: %s", exc)
