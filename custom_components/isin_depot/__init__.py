from __future__ import annotations

import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from . import services as svc  # enthält async_setup_services(hass)
from .const import (
    DATA_TX_DATA,
    DATA_TX_STORE,
    DOMAIN,
)
from .helpers_storage import DepotStore

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["sensor"]


async def _ensure_storage_ready(hass: HomeAssistant) -> None:
    """Lädt den Storage einmalig und legt Referenzen in hass.data ab."""
    hass.data.setdefault(DOMAIN, {})

    if DATA_TX_STORE in hass.data[DOMAIN] and DATA_TX_DATA in hass.data[DOMAIN]:
        return

    store = DepotStore(hass)
    await store.async_load()

    # Store-Objekt und die *interne* Daten-Map veröffentlichen.
    # Sensoren lesen aus DATA_TX_DATA (reines Dict), Services arbeiten über DepotStore.
    hass.data[DOMAIN][DATA_TX_STORE] = store
    # Achtung: Zugriff auf _data ist bewusst – Live-Referenz für Read-Only-Nutzung der Sensoren.
    hass.data[DOMAIN][DATA_TX_DATA] = store._data  # type: ignore[attr-defined]


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Set up the isin_depot domain (storage + services)."""
    await _ensure_storage_ready(hass)

    # Zentrale Service-Registrierung (investment_update/delete, transaction_add,
    # convenience services etc.). Doppel-Registrierungen vermeiden!
    await svc.async_setup_services(hass)

    _LOGGER.debug("isin_depot: setup complete (storage ready, services registered)")
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up a config entry (forward platforms)."""
    await _ensure_storage_ready(hass)

    # Sensor-Plattform laden (für Depot-, Instrument- und Investment-Sensoren).
    await hass.config_entries.async_forward_entry_setups(entry, ["sensor"])

    _LOGGER.debug("isin_depot: entry setup done for %s", entry.entry_id)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    ok = await hass.config_entries.async_unload_platforms(entry, ["sensor"])
    if ok:
        _LOGGER.debug("isin_depot: entry unloaded for %s", entry.entry_id)
    return ok
