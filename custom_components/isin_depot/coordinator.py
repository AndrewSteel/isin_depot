from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api_client import IngApiClient, IngApiError
from .const import (
    CONF_EXCHANGE_CODE,
    CONF_ISIN,
    CONF_UPDATE_INTERVAL,
    DEFAULT_UPDATE_INTERVAL,
    OPEN_UPDATE_INTERVAL,
    CLOSED_UPDATE_INTERVAL,
    DOMAIN,
)
from .market_hours import MARKET_HOURS, WEEKDAYS

_LOGGER = logging.getLogger(__name__)


class QuotesCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Coordinate quote updates for a single (ISIN, exchange)."""

    def __init__(self, hass, config: dict) -> None:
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

    def set_update_interval(self, seconds: int) -> None:
        self.update_interval = timedelta(seconds=int(seconds))

    def _is_market_open(self, exchange_code: str | None) -> bool | None:
        """Return True/False if known, else None when unknown exchange."""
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
            return now_local >= open_dt or now_local <= close_dt
        return open_dt <= now_local <= close_dt

    async def _async_update_data(self) -> dict[str, Any]:
        isin = self.config[CONF_ISIN]
        exchange_code: str | None = self.config.get(CONF_EXCHANGE_CODE)

        market_state = self._is_market_open(exchange_code)

        # Unknown hours → fetch with user interval
        if market_state is None:
            try:
                return await self.client.fetch_instrument_header(isin, exchange_code=exchange_code)
            except IngApiError as err:
                raise UpdateFailed(err) from err

        # Known hours → adjust polling
        desired = OPEN_UPDATE_INTERVAL if market_state else CLOSED_UPDATE_INTERVAL
        if int(self.update_interval.total_seconds()) != int(desired):
            self.set_update_interval(desired)

        if market_state is False and self.data is not None:
            return self.data

        try:
            data = await self.client.fetch_instrument_header(isin, exchange_code=exchange_code)
        except IngApiError as err:
            raise UpdateFailed(err) from err

        # Fallback to API default if price is None
        if data and ("price" not in data or data.get("price") is None):
            try:
                data = await self.client.fetch_instrument_header(isin, exchange_code=None)
            except IngApiError as err2:
                raise UpdateFailed(err2) from err2

        return data
