"""
Config flow for the isin_depot integration.

UI exposes only entry-creating actions:
- Create Depot
- Add Instrument (ISIN -> select exchange/currency)
- Add Investment (with initial BUY bootstrap)

Other actions are services. The options flow ("gear") allows:
- Depot: rename (unique title guard)
- Instrument: change selected exchange/currency and update interval
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import aiohttp_client
from homeassistant.helpers.selector import (
    DateSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
)

from .api_client import IngApiClient, IngApiError
from .const import (
    CONF_CURRENCY,
    CONF_CURRENCY_NAME,
    CONF_CURRENCY_SIGN,
    CONF_EXCHANGE_CODE,
    CONF_EXCHANGE_NAME,
    CONF_INSTRUMENT_ENTRY_ID,
    CONF_ISIN,
    CONF_PARENT_ID,
    CONF_UPDATE_INTERVAL,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    ENTRY_TYPE,
    ENTRY_TYPE_DEPOT,
    ENTRY_TYPE_INSTRUMENT,
    ENTRY_TYPE_INVESTMENT,
)
from .coordinator import get_coordinator_for_instrument
from .helpers import parse_decimal_to_float

CURRENCIES_GUESS = ["EUR", "USD", "GBP", "CHF"]

_LOGGER = logging.getLogger(__name__)


def _existing_entries(
    hass: HomeAssistant, entry_type: str | None = None
) -> list[config_entries.ConfigEntry]:
    """Return existing entries for this domain (optionally filtered by type)."""
    items = [e for e in hass.config_entries.async_entries(DOMAIN)]
    if entry_type:
        items = [e for e in items if e.data.get(ENTRY_TYPE) == entry_type]
    return items


def _existing_depots(hass: HomeAssistant) -> dict[str, str]:
    """Map depot title -> entry_id for quick selector population."""
    out: dict[str, str] = {}
    for e in _existing_entries(hass, ENTRY_TYPE_DEPOT):
        out[e.title] = e.entry_id
    return out


def _existing_instruments(hass: HomeAssistant) -> list[config_entries.ConfigEntry]:
    """Return all Instrument entries."""
    return _existing_entries(hass, ENTRY_TYPE_INSTRUMENT)


def _existing_investments(hass: HomeAssistant) -> list[config_entries.ConfigEntry]:
    """Return all Investment entries."""
    return _existing_entries(hass, ENTRY_TYPE_INVESTMENT)


def _instrument_label(e: config_entries.ConfigEntry) -> str:
    """Build a concise instrument label for selectors."""
    isin = e.data.get(CONF_ISIN, "—")
    ex = e.data.get(CONF_EXCHANGE_CODE, "—")
    cur = e.data.get(CONF_CURRENCY_SIGN, "—")
    return f"{isin} · {ex} · {cur}"


def _parse_float(hass: HomeAssistant, raw: Any) -> float:
    """Helper converting localized decimal strings to float."""
    if raw is None or raw == "":
        return 0.0
    if isinstance(raw, (int, float)):
        return float(raw)
    return parse_decimal_to_float(hass, str(raw))


def _depot_title(hass: HomeAssistant, depot_id: str) -> str:
    """Resolve a depot's human title from its entry id."""
    e = hass.config_entries.async_get_entry(depot_id)
    return (e.title if e else "Depot") or "Depot"


class IsinDepotConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """
    ConfigFlow for isin_depot.

    Only "create depot", "add instrument" and "add investment" are exposed in the UI.
    All other functionality is provided via services.
    """

    VERSION = 1

    def __init__(self) -> None:
        self._isin: str | None = None
        self._items: list[dict[str, Any]] = []
        self._fx_name: str | None = None  # instrument name from exchanges response

    # ------------------ Entry: user ------------------

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Entry step. If no depot exists yet, redirect to depot creation."""
        if not _existing_depots(self.hass):
            return await self.async_step_create_depot()
        return self.async_show_menu(
            step_id="user",
            menu_options=[
                "create_depot",
                "add_instrument",
                "add_investment",
            ],
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Return the options flow for a given entry."""
        return IsinDepotOptionsFlow(entry)

    # ------------------ Depot ------------------

    async def async_step_create_depot(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Create a depot config entry."""
        errors: dict[str, str] = {}

        if user_input is not None:
            name = (user_input[CONF_NAME] or "").strip()
            currency = user_input[CONF_CURRENCY]

            for e in _existing_entries(self.hass, ENTRY_TYPE_DEPOT):
                if e.title == name:
                    errors["base"] = "depot_name_exists"
                    break

            if not errors:
                await self.async_set_unique_id(f"depot:{name.lower()}")
                self._abort_if_unique_id_configured()
                data = {
                    ENTRY_TYPE: ENTRY_TYPE_DEPOT,
                    CONF_NAME: name,
                    CONF_CURRENCY: currency,
                }
                _LOGGER.debug(
                    "create_depot | create_entry title=%s data=%s", name, data
                )
                return self.async_create_entry(title=name, data=data)

        default_currency = (
            getattr(getattr(self.hass, "config", None), "currency", None)
            or CURRENCIES_GUESS[0]
        )
        schema = vol.Schema(
            {
                vol.Required(CONF_NAME): TextSelector(TextSelectorConfig(type="text")),
                vol.Required(
                    CONF_CURRENCY, default=str(default_currency)
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=CURRENCIES_GUESS, mode=SelectSelectorMode.DROPDOWN
                    )
                ),
            }
        )
        return self.async_show_form(
            step_id="create_depot", data_schema=schema, errors=errors
        )

    # ------------------ Instrument ------------------

    async def async_step_add_instrument(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Entry point for instrument creation."""
        return await self.async_step_add_instrument_isin(user_input)

    async def async_step_add_instrument_isin(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """
        Ask for ISIN and immediately validate uniqueness before loading exchanges.

        We reject creating a second instrument for the same ISIN.
        """
        errors: dict[str, str] = {}

        if user_input is not None:
            isin = (user_input.get(CONF_ISIN) or "").strip().upper()
            if not isin or len(isin) != 12:
                errors["base"] = "invalid_isin"
            else:
                # Early duplicate check by ISIN only
                for e in _existing_entries(self.hass, ENTRY_TYPE_INSTRUMENT):
                    if (e.data.get(CONF_ISIN) or "").upper() == isin:
                        errors["base"] = "isin_exists"
                        break

            if not errors:
                session = aiohttp_client.async_get_clientsession(self.hass)
                client = IngApiClient(session)
                try:
                    data = await client.fetch_exchanges(isin)
                except IngApiError as ex:
                    _LOGGER.debug("add_instrument_isin | fetch_exchanges error: %s", ex)
                    errors["base"] = "cannot_connect"
                else:
                    items = (data or {}).get("items") or []
                    _LOGGER.debug(
                        "add_instrument_isin | fetched exchanges isin=%s items_count=%s",
                        isin,
                        len(items),
                    )
                    if not items:
                        errors["base"] = "no_exchanges"
                    else:
                        self._isin = isin
                        self._items = items
                        self._fx_name = (data or {}).get("name") or None
                        return await self.async_step_add_instrument_select()

        schema = vol.Schema(
            {vol.Required(CONF_ISIN): TextSelector(TextSelectorConfig(type="text"))}
        )
        return self.async_show_form(
            step_id="add_instrument_isin", data_schema=schema, errors=errors
        )

    def _build_select_options_and_schema(
        self,
        items: list[dict[str, Any]],
        default_ex_override: str | None = None,
        default_ccy_override: str | None = None,
        default_interval_override: int | None = None,
    ) -> tuple[list[dict[str, str]], list[dict[str, str]], vol.Schema]:
        """Build UI selectors for exchange and currency taken from exchanges payload."""
        currencies: dict[str, str] = {}
        default_exchange_code: str | None = None
        exchange_options: list[dict[str, str]] = []

        for it in items:
            ex_code = str(it.get("exchangeCode") or "")
            ex_name = str(it.get("exchangeName") or ex_code)
            if not default_exchange_code:
                default_exchange_code = ex_code
            exchange_options.append(
                {"label": f"{ex_name} ({ex_code})", "value": ex_code}
            )

            c_sign = str(it.get("currencySign") or it.get("currencyIsoCode") or "")
            c_name = str(it.get("currencyName") or c_sign)
            if c_sign and c_sign not in currencies:
                currencies[c_sign] = c_name

        currency_options = [
            {"label": f"{sign} - {name}", "value": sign}
            for sign, name in currencies.items()
        ]

        default_ex = (
            default_ex_override
            or default_exchange_code
            or (exchange_options[0]["value"] if exchange_options else "")
        )
        default_ccy = default_ccy_override or (
            currency_options[0]["value"] if currency_options else "EUR"
        )
        default_interval = (
            default_interval_override
            if default_interval_override is not None
            else DEFAULT_UPDATE_INTERVAL
        )

        _LOGGER.debug(
            "add_instrument_select | build schema defaults ex=%s ccy=%s interval=%s | options_ex=%s | options_ccy=%s",
            default_ex,
            default_ccy,
            default_interval,
            [o["value"] for o in exchange_options],
            [o["value"] for o in currency_options],
        )

        schema = vol.Schema(
            {
                vol.Required(CONF_EXCHANGE_CODE, default=default_ex): SelectSelector(
                    SelectSelectorConfig(
                        options=exchange_options, mode=SelectSelectorMode.DROPDOWN
                    )
                ),
                vol.Required(CONF_CURRENCY_SIGN, default=default_ccy): SelectSelector(
                    SelectSelectorConfig(
                        options=currency_options, mode=SelectSelectorMode.DROPDOWN
                    )
                ),
                vol.Required(
                    CONF_UPDATE_INTERVAL, default=default_interval
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=15, max=3600, step=5, mode=NumberSelectorMode.BOX
                    )
                ),
            }
        )
        return exchange_options, currency_options, schema

    async def async_step_add_instrument_select(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Let the user choose exchange, currency and polling interval."""
        errors: dict[str, str] = {}

        _exchange_opts, currency_opts, schema = self._build_select_options_and_schema(
            self._items
        )

        if user_input is not None:
            ex_code = user_input[CONF_EXCHANGE_CODE]
            interval = int(user_input[CONF_UPDATE_INTERVAL])
            ccy_sign = user_input[CONF_CURRENCY_SIGN]

            selected = None
            for it in self._items:
                if str(it.get("exchangeCode") or "") == ex_code:
                    selected = it
                    break

            if not selected:
                errors["base"] = "no_exchanges"
            else:
                ex_name = str(selected.get("exchangeName") or ex_code)

                # best-effort currency name
                ccy_name: str = ""
                for it in self._items:
                    sign = str(
                        it.get("currencySign") or it.get("currencyIsoCode") or ""
                    )
                    if sign == ccy_sign:
                        ccy_name = str(it.get("currencyName") or ccy_sign)
                        break
                if not ccy_name:
                    for opt in currency_opts:
                        if opt["value"] == ccy_sign:
                            lab = opt["label"]
                            ccy_name = (
                                lab.split(" - ", 1)[1] if " - " in lab else ccy_sign
                            )
                            break

                data = {
                    ENTRY_TYPE: ENTRY_TYPE_INSTRUMENT,
                    CONF_ISIN: self._isin,
                    CONF_EXCHANGE_CODE: ex_code,
                    CONF_EXCHANGE_NAME: ex_name,
                    CONF_CURRENCY_SIGN: ccy_sign,
                    CONF_CURRENCY_NAME: ccy_name or ccy_sign,
                }
                options = {CONF_UPDATE_INTERVAL: interval}

                # Unique by ISIN to prevent duplicates
                await self.async_set_unique_id(f"instrument:{self._isin}")
                self._abort_if_unique_id_configured()

                # Title as "{name} ({ISIN})"
                inst_name = self._fx_name or self._isin or ""
                title = f"{inst_name} ({self._isin})"

                _LOGGER.debug(
                    "add_instrument_select | create_entry title=%s data=%s options=%s",
                    title,
                    data,
                    options,
                )
                return self.async_create_entry(title=title, data=data, options=options)

        return self.async_show_form(
            step_id="add_instrument_select", data_schema=schema, errors=errors
        )

    # ------------------ Investment (initial BUY) ------------------

    async def async_step_add_investment(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Create an Investment entry and bootstrap it with an initial BUY transaction."""
        depots = _existing_depots(self.hass)
        if not depots:
            return self.async_abort(reason="no_depots")

        errors: dict[str, str] = {}
        inst_entries = _existing_instruments(self.hass)
        inst_opts = [
            {"label": _instrument_label(e), "value": e.entry_id} for e in inst_entries
        ]
        depot_opts = [{"label": t, "value": i} for t, i in depots.items()]

        schema = vol.Schema(
            {
                vol.Required(CONF_PARENT_ID): SelectSelector(
                    SelectSelectorConfig(
                        options=depot_opts, mode=SelectSelectorMode.DROPDOWN
                    )
                ),
                vol.Required(CONF_INSTRUMENT_ENTRY_ID): SelectSelector(
                    SelectSelectorConfig(
                        options=inst_opts, mode=SelectSelectorMode.DROPDOWN
                    )
                ),
                vol.Required("qty"): TextSelector(TextSelectorConfig(type="text")),
                vol.Required("buy_price"): TextSelector(
                    TextSelectorConfig(type="text")
                ),
                vol.Required("fees"): TextSelector(TextSelectorConfig(type="text")),
                vol.Required(
                    "buy_date", default=date.today().isoformat()
                ): DateSelector(),
                vol.Optional("ext_id"): TextSelector(TextSelectorConfig(type="text")),
                vol.Optional("note"): TextSelector(TextSelectorConfig(type="text")),
            }
        )

        if user_input is not None:
            try:
                qty = _parse_float(self.hass, user_input.get("qty"))
                price = _parse_float(self.hass, user_input.get("buy_price"))
                fees = _parse_float(self.hass, user_input.get("fees"))
                buy_date_raw = str(user_input.get("buy_date") or "").strip()
                _ = date.fromisoformat(buy_date_raw) if buy_date_raw else None
            except ValueError:
                errors["base"] = "invalid_date_required"
            except Exception:
                errors["base"] = "invalid_decimal"
            else:
                depot_id = user_input[CONF_PARENT_ID]
                inst_entry_id = user_input[CONF_INSTRUMENT_ENTRY_ID]
                inst_entry = next(
                    (e for e in inst_entries if e.entry_id == inst_entry_id), None
                )
                if not inst_entry:
                    errors["base"] = "instrument_not_found"

                if not errors:
                    isin = inst_entry.data.get(CONF_ISIN)

                    data = {
                        ENTRY_TYPE: ENTRY_TYPE_INVESTMENT,
                        CONF_PARENT_ID: depot_id,
                        "isin": isin,
                        "instrument_entry_id_preferred": inst_entry_id,
                        "bootstrap_tx": {
                            "type": "BUY",
                            "date": buy_date_raw,
                            "qty": qty,
                            "price": price,
                            "fees": fees,
                            "instrument_entry_id": inst_entry_id,
                            "ext_id": user_input.get("ext_id"),
                            "note": user_input.get("note"),
                        },
                    }

                    title = f"{_depot_title(self.hass, depot_id)} · {isin}"

                    await self.async_set_unique_id(f"investment:{depot_id}:{isin}")
                    self._abort_if_unique_id_configured()
                    _LOGGER.debug(
                        "add_investment | create_entry title=%s data=%s", title, data
                    )
                    return self.async_create_entry(title=title, data=data)

        return self.async_show_form(
            step_id="add_investment", data_schema=schema, errors=errors
        )


class IsinDepotOptionsFlow(config_entries.OptionsFlow):
    """Options flow for Depot/Instrument entries."""

    def __init__(self, entry: config_entries.ConfigEntry) -> None:
        self._entry = entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Route based on entry type."""
        et = self._entry.data.get(ENTRY_TYPE)
        if et == ENTRY_TYPE_DEPOT:
            return await self._step_depot(user_input)
        if et == ENTRY_TYPE_INSTRUMENT:
            return await self._step_instrument(user_input)
        return self.async_abort(reason="no_options")

    async def _step_depot(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Allow renaming depot title (unique guard)."""
        errors: dict[str, str] = {}
        current_name = (
            self._entry.data.get(CONF_NAME) or self._entry.title or ""
        ).strip()

        schema = vol.Schema(
            {
                vol.Required(CONF_NAME, default=current_name): TextSelector(
                    TextSelectorConfig(type="text")
                )
            }
        )

        if user_input is None:
            return self.async_show_form(step_id="init", data_schema=schema)

        new_name = (user_input[CONF_NAME] or "").strip()
        for e in _existing_entries(self.hass, ENTRY_TYPE_DEPOT):
            if e.entry_id != self._entry.entry_id and (e.title or "") == new_name:
                errors["base"] = "depot_name_exists"
                break

        if errors:
            return self.async_show_form(
                step_id="init", data_schema=schema, errors=errors
            )

        new_data = dict(self._entry.data)
        new_data[CONF_NAME] = new_name
        _LOGGER.debug(
            "options_flow.depot write | entry_id=%s | write_title=%s | write_data=%s",
            self._entry.entry_id,
            new_name,
            new_data,
        )
        self.hass.config_entries.async_update_entry(
            self._entry, title=new_name, data=new_data
        )
        return self.async_create_entry(title="", data={})

    async def _step_instrument(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Change selected exchange/currency and update interval for an instrument."""
        errors: dict[str, str] = {}
        isin = self._entry.data.get(CONF_ISIN)
        session = aiohttp_client.async_get_clientsession(self.hass)
        client = IngApiClient(session)

        items: list[dict[str, Any]] = []
        try:
            data = await client.fetch_exchanges(isin)
            items = (data or {}).get("items") or []
            _LOGGER.debug(
                "options_flow.instrument fetched exchanges | entry_id=%s | isin=%s | items_count=%s | codes=%s",
                self._entry.entry_id,
                isin,
                len(items),
                [str(i.get("exchangeCode") or "") for i in items],
            )
        except IngApiError as ex:
            _LOGGER.debug("options_flow.instrument fetch_exchanges error: %s", ex)
            errors["base"] = "cannot_connect"

        default_ex = self._entry.data.get(CONF_EXCHANGE_CODE)
        default_ccy = self._entry.data.get(CONF_CURRENCY_SIGN)
        default_interval = self._entry.options.get(
            CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL
        )

        _, _, schema = IsinDepotConfigFlow()._build_select_options_and_schema(
            items, default_ex, default_ccy, default_interval
        )

        if user_input is None:
            _LOGGER.debug(
                "options_flow.instrument show_form defaults | entry_id=%s | default_ex=%s | default_ccy=%s | default_interval=%s",
                self._entry.entry_id,
                default_ex,
                default_ccy,
                default_interval,
            )
            return self.async_show_form(
                step_id="init", data_schema=schema, errors=errors
            )

        ex_code = user_input[CONF_EXCHANGE_CODE]
        ccy_sign = user_input[CONF_CURRENCY_SIGN]
        interval = int(user_input[CONF_UPDATE_INTERVAL])

        ex_name = ex_code
        for it in items:
            if str(it.get("exchangeCode") or "") == ex_code:
                ex_name = str(it.get("exchangeName") or ex_code)
                break

        ccy_name = ccy_sign
        for it in items:
            sign = str(it.get("currencySign") or it.get("currencyIsoCode") or "")
            if sign == ccy_sign:
                ccy_name = str(it.get("currencyName") or ccy_sign)
                break

        new_data = dict(self._entry.data)
        new_data[CONF_EXCHANGE_CODE] = ex_code
        new_data[CONF_EXCHANGE_NAME] = ex_name
        new_data[CONF_CURRENCY_SIGN] = ccy_sign
        new_data[CONF_CURRENCY_NAME] = ccy_name

        new_options = dict(self._entry.options)
        new_options[CONF_UPDATE_INTERVAL] = interval

        _LOGGER.debug(
            "options_flow.instrument write | entry_id=%s | write_data=%s | write_options=%s",
            self._entry.entry_id,
            new_data,
            new_options,
        )

        # Persist
        self.hass.config_entries.async_update_entry(
            self._entry, data=new_data, options=new_options
        )

        # Trigger refresh
        coord = await get_coordinator_for_instrument(self.hass, self._entry.entry_id)
        if coord:
            await coord.async_request_refresh()
            _LOGGER.debug(
                "options_flow.instrument refresh done | entry_id=%s | coordinator.price=%s",
                self._entry.entry_id,
                getattr(coord, "price", None),
            )

        return self.async_create_entry(title="", data={})
