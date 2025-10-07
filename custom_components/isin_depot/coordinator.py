from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api_client import IngApiClient, IngApiError
from .const import (
    CLOSED_UPDATE_INTERVAL,
    CONF_EXCHANGE_CODE,
    CONF_ISIN,
    CONF_UPDATE_INTERVAL,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    OPEN_UPDATE_INTERVAL,
)
from .market_hours import MARKET_HOURS, WEEKDAYS

_LOGGER = logging.getLogger(__name__)

# hass.data key for coordinator registry
DATA_COORDS = "coordinators"


class QuotesCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinate quote updates for a single (ISIN, exchange)."""

    def __init__(self, hass: HomeAssistant, config: dict) -> None:
        self.hass = hass
        self.config = config
        self.session = async_get_clientsession(hass)
        self.client = IngApiClient(self.session)

        interval = int(config.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL))
        super().__init__(
            hass,
            logger=_LOGGER,
            name=f"{DOMAIN} QuotesCoordinator",
            update_interval=timedelta(seconds=interval),
        )

        # Convenience: last price cached (float)
        self.price: float | None = None

    def set_update_interval(self, seconds: int) -> None:
        """Dynamically adjust update interval (e.g., market open/closed)."""
        self.update_interval = timedelta(seconds=int(seconds))

    def _is_market_open(self, exchange_code: str | None) -> bool | None:
        """Return True/False if known, else None when unknown exchange code."""
        if not exchange_code:
            return None
        info = MARKET_HOURS.get(exchange_code)
        if not info:
            return None

        tz = ZoneInfo(info["tz"]) if info.get("tz") else dt_util.DEFAULT_TIME_ZONE
        now_local = datetime.now(tz)
        wd_key = WEEKDAYS[now_local.weekday()]
        open_str = str(info.get("open", {}).get(wd_key) or "").strip()
        close_str = str(info.get("close", {}).get(wd_key) or "").strip()
        if not open_str or not close_str:
            return False

        o_h, o_m = map(int, open_str.split(":"))
        c_h, c_m = map(int, close_str.split(":"))
        open_dt = now_local.replace(hour=o_h, minute=o_m, second=0, microsecond=0)
        close_dt = now_local.replace(hour=c_h, minute=c_m, second=0, microsecond=0)
        if close_dt <= open_dt:  # overnight session
            close_dt = close_dt + timedelta(days=1)

        return open_dt <= now_local <= close_dt

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch latest instrument header (price) and adapt interval to market state."""
        isin = str(self.config.get(CONF_ISIN) or "")
        exchange_code = self.config.get(CONF_EXCHANGE_CODE)

        market_state = self._is_market_open(exchange_code)
        desired = OPEN_UPDATE_INTERVAL if market_state else CLOSED_UPDATE_INTERVAL
        if int(self.update_interval.total_seconds()) != int(desired):
            self.set_update_interval(desired)

        try:
            data = await self.client.fetch_instrument_header(
                isin, exchange_code=exchange_code
            )
        except IngApiError as err:
            raise UpdateFailed(err) from err

        # Fallback to default exchange if specific exchange returns no price
        if data and ("price" not in data or data.get("price") is None):
            try:
                data = await self.client.fetch_instrument_header(
                    isin, exchange_code=None
                )
            except IngApiError as err2:
                raise UpdateFailed(err2) from err2

        # Cache convenience price
        try:
            self.price = float(data.get("price") or 0.0) if data else 0.0
        except Exception:
            self.price = 0.0

        return data or {}


def _coordinator_key(instrument_entry_id: str) -> str:
    """Build a stable key for the coordinator registry."""
    return f"instrument:{instrument_entry_id}"


async def get_coordinator_for_instrument(
    hass: HomeAssistant, instrument_entry_id: str | None
) -> QuotesCoordinator | None:
    """Get or lazily create a QuotesCoordinator for a given instrument config entry id."""
    if not instrument_entry_id:
        return None

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN].setdefault(DATA_COORDS, {})
    coords: dict[str, QuotesCoordinator] = hass.data[DOMAIN][DATA_COORDS]

    key = _coordinator_key(instrument_entry_id)
    coord = coords.get(key)
    if coord:
        return coord

    entry = hass.config_entries.async_get_entry(instrument_entry_id)
    if not entry:
        return None

    # Merge source config from data + options (options override)
    cfg = dict(entry.data)
    cfg.update(entry.options or {})

    coord = QuotesCoordinator(hass, cfg)
    coords[key] = coord
    await coord.async_config_entry_first_refresh()
    return coord
