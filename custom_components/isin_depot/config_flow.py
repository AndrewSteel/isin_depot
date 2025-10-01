from __future__ import annotations

from datetime import date
from typing import Any, Dict, List

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import aiohttp_client
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    DateSelector,
    DateSelectorConfig,
)

from .api_client import IngApiClient, IngApiError
from .helpers import parse_decimal_to_float
from .const import (
    CONF_CURRENCY,
    CONF_CURRENCY_NAME,
    CONF_CURRENCY_SIGN,
    CONF_EXCHANGE_CODE,
    CONF_EXCHANGE_NAME,
    CONF_UPDATE_INTERVAL,
    CONF_ISIN,
    CONF_NAME,
    CONF_PARENT_ID,
    CONF_QTY,
    CONF_BUY_PRICE,
    CONF_BUY_DATE,
    CONF_FEES,
    CONF_INSTRUMENT_ENTRY_ID,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    ENTRY_TYPE,
    ENTRY_TYPE_DEPOT,
    ENTRY_TYPE_INSTRUMENT,
    ENTRY_TYPE_INVESTMENT,
)

CURRENCIES_GUESS = ["EUR", "USD", "GBP", "CHF", "JPY"]


# ---------- Helpers ----------
def _existing_entries(hass: HomeAssistant, entry_type: str | None = None):
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry_type is None or entry.data.get(ENTRY_TYPE) == entry_type:
            yield entry

def _existing_depots(hass: HomeAssistant) -> Dict[str, str]:
    return {entry.title: entry.entry_id for entry in _existing_entries(hass, ENTRY_TYPE_DEPOT)}

def _existing_instruments(hass: HomeAssistant) -> List[config_entries.ConfigEntry]:
    return list(_existing_entries(hass, ENTRY_TYPE_INSTRUMENT))

def _instrument_label(entry: config_entries.ConfigEntry) -> str:
    d = entry.data
    isin = d.get(CONF_ISIN, "")
    ex = d.get(CONF_EXCHANGE_CODE) or "default"
    cs = d.get(CONF_CURRENCY_SIGN) or ""
    return f"{isin} • {ex} • {cs}"


class IsinDepotConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    # --- Entry: choose action (or jump to depot creation if none exists)
    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        if not _existing_depots(self.hass):
            return await self.async_step_create_depot()
        return self.async_show_menu(step_id="user", menu_options=["create_depot", "add_instrument", "add_investment"])

    # --- Depot creation ---
    async def async_step_create_depot(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            name = user_input[CONF_NAME].strip()
            currency = user_input[CONF_CURRENCY]
            # unique depot names
            for e in _existing_entries(self.hass, ENTRY_TYPE_DEPOT):
                if e.title == name:
                    errors["base"] = "depot_name_exists"
                    break
            if not errors:
                await self.async_set_unique_id(f"depot:{name.lower()}")
                self._abort_if_unique_id_configured()
                data = {ENTRY_TYPE: ENTRY_TYPE_DEPOT, CONF_NAME: name, CONF_CURRENCY: currency}
                return self.async_create_entry(title=name, data=data)

        default_currency = getattr(getattr(self.hass, "config", None), "currency", None) or CURRENCIES_GUESS[0]
        schema = vol.Schema({
            vol.Required(CONF_NAME): TextSelector(TextSelectorConfig(type="text")),
            vol.Required(CONF_CURRENCY, default=str(default_currency)): SelectSelector(
                SelectSelectorConfig(options=CURRENCIES_GUESS, mode=SelectSelectorMode.DROPDOWN)
            ),
        })
        return self.async_show_form(step_id="create_depot", data_schema=schema, errors=errors)

    # --- Instrument creation: Step 1: ISIN -> fetch exchanges ---
    async def async_step_add_instrument(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            isin = str(user_input[CONF_ISIN]).strip().upper()
            if len(isin) != 12 or not isin.isalnum():
                errors[CONF_ISIN] = "invalid_isin"
            else:
                session = aiohttp_client.async_get_clientsession(self.hass)
                client = IngApiClient(session)
                try:
                    data = await client.fetch_exchanges(isin)
                except IngApiError:
                    errors["base"] = "cannot_connect"
                else:
                    items = data.get("items") or []
                    if not items:
                        errors["base"] = "no_exchanges"
                    else:
                        self._isin = isin
                        self._items = items
                        return await self.async_step_add_instrument_select()

        schema = vol.Schema({vol.Required(CONF_ISIN): TextSelector(TextSelectorConfig(type="text"))})
        return self.async_show_form(step_id="add_instrument", data_schema=schema, errors=errors)

    async def async_step_add_instrument_select(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}

        # Build exchange & currency option lists
        enriched: list[dict[str, Any]] = []
        currencies: dict[str, str] = {}
        default_exchange_code: str | None = None

        for it in self._items:
            code = str(it.get("exchangeCode") or "")
            name = str(it.get("exchangeName") or "")
            cs = str(it.get("currencySign") or it.get("currencyIsoCode") or "")
            cn = str(it.get("currencyName") or "")
            is_default = bool(it.get("isDefault") is True)
            is_realtime = bool(it.get("isRealtime") is True)
            sort_order = it.get("sortOrder")
            if cs:
                currencies[cs] = cn or cs
            if is_default:
                default_exchange_code = code
            enriched.append(
                {
                    "code": code,
                    "name": name,
                    "is_default": is_default,
                    "is_realtime": is_realtime,
                    "sort_order": sort_order if isinstance(sort_order, int) else 9999,
                }
            )

        def _rank(e: dict[str, Any]) -> int:
            if e["is_default"]:
                return 0
            if e["is_realtime"]:
                return 1
            return 2

        enriched.sort(key=lambda e: (_rank(e), e["sort_order"], e["code"]))
        exchange_options = [
            {"value": e["code"], "label": (f"{e['name']} ({e['code']})" if e["name"] else e["code"]) + (" ⭐" if e["is_default"] else "") + (" ⚡" if e["is_realtime"] else "")}
            for e in enriched
        ]
        currency_options = [
            {"value": sign, "label": f"{sign} - {name}" if name and name != sign else sign}
            for sign, name in currencies.items()
        ]

        schema = vol.Schema(
            {
                vol.Required(CONF_EXCHANGE_CODE, default=default_exchange_code or (exchange_options[0]["value"] if exchange_options else "")): SelectSelector(
                    SelectSelectorConfig(options=exchange_options, mode=SelectSelectorMode.DROPDOWN)
                ),
                vol.Required(CONF_CURRENCY_SIGN, default=(currency_options[0]["value"] if currency_options else "EUR")): SelectSelector(
                    SelectSelectorConfig(options=currency_options, mode=SelectSelectorMode.DROPDOWN)
                ),
                vol.Required(CONF_UPDATE_INTERVAL, default=DEFAULT_UPDATE_INTERVAL): NumberSelector(
                    NumberSelectorConfig(min=15, max=3600, step=5, mode=NumberSelectorMode.BOX)
                ),
            }
        )

        if user_input is not None:
            ex_code = user_input[CONF_EXCHANGE_CODE]
            curr_sign = user_input[CONF_CURRENCY_SIGN]
            interval = int(user_input[CONF_UPDATE_INTERVAL])

            # Resolve friendly names
            ex_name = None
            curr_name = None
            for it in self._items:
                if str(it.get("exchangeCode")) == ex_code:
                    ex_name = str(it.get("exchangeName"))
                if (it.get("currencySign") or it.get("currencyIsoCode")) == curr_sign:
                    curr_name = str(it.get("currencyName") or curr_sign)

            data = {
                ENTRY_TYPE: ENTRY_TYPE_INSTRUMENT,
                CONF_ISIN: self._isin,
                CONF_EXCHANGE_CODE: ex_code,
                CONF_EXCHANGE_NAME: ex_name,
                CONF_CURRENCY_SIGN: curr_sign,
                CONF_CURRENCY_NAME: curr_name,
            }
            options = {CONF_UPDATE_INTERVAL: interval}

            await self.async_set_unique_id(f"instrument:{self._isin}:{ex_code}")
            self._abort_if_unique_id_configured()
            title = f"{self._isin} ({ex_code})"
            return self.async_create_entry(title=title, data=data, options=options)

        return self.async_show_form(step_id="add_instrument_select", data_schema=schema, errors=errors)

    # --- Investment creation: pick depot + instrument, then numbers/date ---
    async def async_step_add_investment(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        depots = _existing_depots(self.hass)
        if not depots:
            return self.async_abort(reason="no_depots")

        errors: dict[str, str] = {}
        inst_entries = _existing_instruments(self.hass)
        inst_opts = [{"label": _instrument_label(e), "value": e.entry_id} for e in inst_entries]
        depot_opts = [{"label": t, "value": i} for t, i in depots.items()]

        if user_input is not None:
            parent_id = user_input[CONF_PARENT_ID]
            instrument_entry_id = user_input[CONF_INSTRUMENT_ENTRY_ID]
            if not any(e.entry_id == instrument_entry_id for e in inst_entries):
                errors["base"] = "instrument_not_found"
            else:
                self._ctx = {"parent_id": parent_id, "instrument_entry_id": instrument_entry_id}
                return await self.async_step_add_investment_details()

        schema = vol.Schema({
            vol.Required(CONF_PARENT_ID): SelectSelector(SelectSelectorConfig(options=depot_opts, mode=SelectSelectorMode.DROPDOWN)),
            vol.Required(CONF_INSTRUMENT_ENTRY_ID): SelectSelector(SelectSelectorConfig(options=inst_opts, mode=SelectSelectorMode.DROPDOWN)),
        })
        return self.async_show_form(step_id="add_investment", data_schema=schema, errors=errors)

    async def async_step_add_investment_details(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        ctx = getattr(self, "_ctx", {})
        parent_id = ctx.get("parent_id")
        instrument_entry_id = ctx.get("instrument_entry_id")
        errors: dict[str, str] = {}

        if user_input is not None:
            qty_raw = str(user_input.get(CONF_QTY, "")).strip()
            price_raw = str(user_input.get(CONF_BUY_PRICE, "")).strip()
            fees_raw = str(user_input.get(CONF_FEES, "")).strip()
            buy_date = str(user_input.get(CONF_BUY_DATE) or "")

            try:
                qty = parse_decimal_to_float(self.hass, qty_raw)
                if qty <= 0:
                    raise vol.Invalid("invalid_decimal")
            except vol.Invalid:
                errors[CONF_QTY] = "invalid_decimal"
                qty = 0.0

            try:
                price = parse_decimal_to_float(self.hass, price_raw)
                if price < 0:
                    raise vol.Invalid("invalid_decimal")
            except vol.Invalid:
                errors[CONF_BUY_PRICE] = "invalid_decimal"
                price = 0.0

            try:
                fees = parse_decimal_to_float(self.hass, fees_raw) if fees_raw != "" else 0.0
                if fees < 0:
                    raise vol.Invalid("invalid_decimal")
            except vol.Invalid:
                errors[CONF_FEES] = "invalid_decimal"
                fees = 0.0

            if not buy_date:
                errors[CONF_BUY_DATE] = "invalid_date_required"

            if not errors:
                # Build title from instrument
                inst_entry = next((e for e in _existing_instruments(self.hass) if e.entry_id == instrument_entry_id), None)
                isin = inst_entry.data.get(CONF_ISIN) if inst_entry else "UNKNOWN"
                title = f"{isin} @ {qty}"
                uid = f"investment:{parent_id}:{instrument_entry_id}:{qty}:{buy_date}:{fees}:{price}"
                await self.async_set_unique_id(uid)
                self._abort_if_unique_id_configured()

                data = {
                    ENTRY_TYPE: ENTRY_TYPE_INVESTMENT,
                    CONF_PARENT_ID: parent_id,
                    CONF_INSTRUMENT_ENTRY_ID: instrument_entry_id,
                    CONF_ISIN: isin,
                    CONF_QTY: qty,
                    CONF_BUY_PRICE: price,
                    CONF_FEES: fees,
                    CONF_BUY_DATE: buy_date,
                }
                return self.async_create_entry(title=title, data=data)

        schema = vol.Schema({
            vol.Required(CONF_QTY): TextSelector(TextSelectorConfig(type="text")),
            vol.Required(CONF_BUY_PRICE): TextSelector(TextSelectorConfig(type="text")),
            vol.Optional(CONF_FEES): TextSelector(TextSelectorConfig(type="text")),
            vol.Required(CONF_BUY_DATE, default=date.today().isoformat()): DateSelector(DateSelectorConfig()),
        })
        return self.async_show_form(step_id="add_investment_details", data_schema=schema, errors=errors)

    # No programmatic import flows here (auto-create disabled by design)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry) -> config_entries.OptionsFlow:
        return InstrumentOptionsFlow(config_entry)


class InstrumentOptionsFlow(config_entries.OptionsFlow):
    """Allow changing the polling interval on instrument entries."""

    def __init__(self, entry: config_entries.ConfigEntry) -> None:
        self.entry = entry

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        current = self.entry.options
        schema = vol.Schema({
            vol.Required(CONF_UPDATE_INTERVAL, default=current.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)): NumberSelector(
                NumberSelectorConfig(min=15, max=3600, step=5, mode=NumberSelectorMode.BOX)
            )
        })
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)
