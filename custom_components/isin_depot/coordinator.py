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

DATA_COORDS = "coordinators"


class QuotesCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """
    Coordinate quotes for a single instrument.

    Selected exchange/currency are read from the **current ConfigEntry.data** on each
    update so that options changes (gear) take effect immediately without reloading.
    """

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self.session = async_get_clientsession(hass)
        self.client = IngApiClient(self.session)

        entry = hass.config_entries.async_get_entry(entry_id)
        interval = (
            int(
                (entry.options or {}).get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)
            )
            if entry
            else DEFAULT_UPDATE_INTERVAL
        )

        super().__init__(
            hass,
            logger=_LOGGER,
            name=f"{DOMAIN} QuotesCoordinator",
            update_interval=timedelta(seconds=interval),
        )

        self.price: float | None = None

    def set_update_interval(self, seconds: int) -> None:
        self.update_interval = timedelta(seconds=int(seconds))

    def _is_market_open(self, exchange_code: str | None) -> bool | None:
        if not exchange_code:
            return None
        info = MARKET_HOURS.get(str(exchange_code))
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
        if close_dt <= open_dt:
            close_dt = close_dt + timedelta(days=1)
        return open_dt <= now_local <= close_dt

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch latest quotes. Use selected exchange/currency from current entry.data."""
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        if not entry:
            raise UpdateFailed("ConfigEntry not found")

        isin = str(entry.data.get(CONF_ISIN) or "")
        sel_ex = entry.data.get(CONF_EXCHANGE_CODE)

        # update interval might have changed via options
        wanted_interval = int(
            (entry.options or {}).get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)
        )
        if int(self.update_interval.total_seconds()) != wanted_interval:
            _LOGGER.debug(
                "coordinator.interval adjust (options) | entry_id=%s | old=%s new=%s",
                self.entry_id,
                int(self.update_interval.total_seconds()),
                wanted_interval,
            )
            self.set_update_interval(wanted_interval)

        # adapt polling cadence to market hours (flat line out of hours)
        market_state = self._is_market_open(sel_ex)
        # Nur überschreiben, wenn wir die Stunden kennen (True/False). Bei None -> Nutzerintervall lassen.
        if market_state is not None:
            desired = OPEN_UPDATE_INTERVAL if market_state else CLOSED_UPDATE_INTERVAL
            if int(self.update_interval.total_seconds()) != int(desired):
                _LOGGER.debug(
                    "coordinator.interval adjust (market_hours) | entry_id=%s | market_open=%s | old=%s new=%s",
                    self.entry_id,
                    market_state,
                    int(self.update_interval.total_seconds()),
                    int(desired),
                )
                self.set_update_interval(desired)

        # skip network out of hours if we already have data
        if market_state is False and self.data:
            try:
                self.price = float(self.data.get("price") or self.price or 0.0)
            except Exception:
                pass
            _LOGGER.debug(
                "coordinator.skip fetch (market closed) | entry_id=%s | keep price=%s",
                self.entry_id,
                self.price,
            )
            # Transparenz-Attribute im Rückgabesnapshot aktualisieren
            d = dict(self.data)
            d["marketOpen"] = market_state
            d["effectiveUpdateInterval"] = int(self.update_interval.total_seconds())
            return d

        try:
            exchanges_payload = await self.client.fetch_exchanges(isin)
        except IngApiError as err:
            if self.data:
                _LOGGER.debug(
                    "coordinator.keep_last on error | entry_id=%s | err=%s",
                    self.entry_id,
                    err,
                )
                return self.data
            raise UpdateFailed(err) from err

        header_payload: dict[str, Any] = {}
        try:
            header_payload = await self.client.fetch_instrument_header(isin)
        except IngApiError as err:
            _LOGGER.debug(
                "coordinator.instrumentheader failed (continuing) | entry_id=%s | err=%s",
                self.entry_id,
                err,
            )

        items = (exchanges_payload or {}).get("items") or []
        exchanges = (header_payload or {}).get("exchanges") or []
        name = (
            (header_payload or {}).get("name")
            or (exchanges_payload or {}).get("name")
            or ""
        )
        isin_fx = (exchanges_payload or {}).get("isin") or isin

        # DEBUG: what did we get?
        try:
            codes = [str(i.get("exchangeCode") or "") for i in items]
            _LOGGER.debug(
                "coordinator.exchanges debug | entry_id=%s isin=%s | selected_code=%s | items_count=%s | codes=%s",
                self.entry_id,
                isin_fx,
                sel_ex,
                len(items),
                codes,
            )
        except Exception:
            _LOGGER.debug("coordinator.exchanges debug failed", exc_info=True)

        selected_item = None
        for it in items:
            if str(it.get("exchangeCode") or "") == str(sel_ex or ""):
                selected_item = it
                break

        price = float((selected_item or {}).get("last") or 0.0)
        price_change_date = (selected_item or {}).get("date")

        if selected_item is None and self.data:
            price_change_date = self.data.get("priceChangeDate")

        out: dict[str, Any] = {
            "name": name,
            "isin": isin_fx,
            "price": price,
            "priceChangeDate": price_change_date,
            "additionalMetaInformation": header_payload.get(
                "additionalMetaInformation"
            ),
            "exchangeCode": sel_ex,
            "currencySign": (selected_item or {}).get("currencySign")
            or (selected_item or {}).get("currencyIsoCode"),
            "items": items,
            "exchanges": exchanges,
        }

        self.price = price

        # DEBUG: summarize output snapshot (compact)
        try:
            _LOGGER.debug(
                "coordinator.out | entry_id=%s | sel=%s | price=%s | priceChangeDate=%s | items=%s exchmap=%s",
                self.entry_id,
                sel_ex,
                price,
                price_change_date,
                len(items),
                len(exchanges),
            )
        except Exception:
            pass

        out["marketOpen"] = market_state
        out["effectiveUpdateInterval"] = int(self.update_interval.total_seconds())
        return out


def _coord_key(instrument_entry_id: str) -> str:
    return f"instrument:{instrument_entry_id}"


async def get_coordinator_for_instrument(
    hass: HomeAssistant, instrument_entry_id: str | None
) -> QuotesCoordinator | None:
    """Get or lazily create a QuotesCoordinator bound to an instrument entry id."""
    if not instrument_entry_id:
        return None

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN].setdefault(DATA_COORDS, {})
    coords: dict[str, QuotesCoordinator] = hass.data[DOMAIN][DATA_COORDS]

    key = _coord_key(instrument_entry_id)
    coord = coords.get(key)
    if coord:
        return coord

    coord = QuotesCoordinator(hass, instrument_entry_id)
    coords[key] = coord
    await coord.async_config_entry_first_refresh()
    return coord
