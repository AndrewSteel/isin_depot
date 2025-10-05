from __future__ import annotations

from datetime import date
from typing import Any, Dict, List, Optional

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
    BooleanSelector,
    DateSelector,
)
from homeassistant.const import CONF_NAME

from .const import (
    DOMAIN,
    CONF_CURRENCY,
    CONF_ISIN,
    CONF_PARENT_ID,
    CONF_EXCHANGE_CODE,
    CONF_EXCHANGE_NAME,
    CONF_CURRENCY_SIGN,
    CONF_CURRENCY_NAME,
    CONF_UPDATE_INTERVAL,
    DEFAULT_UPDATE_INTERVAL,
    ENTRY_TYPE,
    ENTRY_TYPE_DEPOT,
    ENTRY_TYPE_INSTRUMENT,
    ENTRY_TYPE_INVESTMENT,
)
from .api_client import IngApiClient, IngApiError
from .helpers import parse_decimal_to_float


CURRENCIES_GUESS = ["EUR", "USD", "GBP", "CHF"]


def _existing_entries(hass: HomeAssistant, entry_type: str | None = None) -> List[config_entries.ConfigEntry]:
    items = [e for e in hass.config_entries.async_entries(DOMAIN)]
    if entry_type:
        items = [e for e in items if e.data.get(ENTRY_TYPE) == entry_type]
    return items


def _existing_depots(hass: HomeAssistant) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for e in _existing_entries(hass, ENTRY_TYPE_DEPOT):
        out[e.title] = e.entry_id
    return out


def _existing_instruments(hass: HomeAssistant) -> List[config_entries.ConfigEntry]:
    return _existing_entries(hass, ENTRY_TYPE_INSTRUMENT)


def _find_investment_by_depot_isin(hass: HomeAssistant, depot_id: str, isin: str) -> Optional[config_entries.ConfigEntry]:
    isin = (isin or "").upper()
    for e in _existing_entries(hass, ENTRY_TYPE_INVESTMENT):
        if e.data.get("parent_id") == depot_id and (e.data.get("isin") or "").upper() == isin:
            return e
    return None


def _instrument_label(e: config_entries.ConfigEntry) -> str:
    isin = e.data.get(CONF_ISIN, "—")
    ex = e.data.get(CONF_EXCHANGE_CODE, "—")
    cur = e.data.get(CONF_CURRENCY_SIGN, "—")
    return f"{isin} · {ex} · {cur}"


def _parse_float(hass: HomeAssistant, raw: Any) -> float:
    if raw is None or raw == "":
        return 0.0
    if isinstance(raw, (int, float)):
        return float(raw)
    return parse_decimal_to_float(hass, str(raw))


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._isin: Optional[str] = None
        self._items: list[dict[str, Any]] = []

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        if not _existing_depots(self.hass):
            return await self.async_step_create_depot()

        return self.async_show_menu(
            step_id="user",
            menu_options=["create_depot", "add_instrument", "add_investment"],
        )

    # ---------------- Depot creation ---------------- #
    async def async_step_create_depot(self, user_input: dict[str, Any] | None = None) -> FlowResult:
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
                data = {ENTRY_TYPE: ENTRY_TYPE_DEPOT, CONF_NAME: name, CONF_CURRENCY: currency}
                return self.async_create_entry(title=name, data=data)

        default_currency = getattr(getattr(self.hass, "config", None), "currency", None) or CURRENCIES_GUESS[0]
        schema = vol.Schema(
            {
                vol.Required(CONF_NAME): TextSelector(TextSelectorConfig(type="text")),
                vol.Required(CONF_CURRENCY, default=str(default_currency)): SelectSelector(
                    SelectSelectorConfig(options=CURRENCIES_GUESS, mode=SelectSelectorMode.DROPDOWN)
                ),
            }
        )
        return self.async_show_form(step_id="create_depot", data_schema=schema, errors=errors)

    # ---------------- Instrument creation ---------------- #
    async def async_step_add_instrument(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        return await self.async_step_add_instrument_isin(user_input)

    async def async_step_add_instrument_isin(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            isin = (user_input.get(CONF_ISIN) or "").strip().upper()
            if not isin or len(isin) != 12:
                errors["base"] = "invalid_isin"
            else:
                session = aiohttp_client.async_get_clientsession(self.hass)
                client = IngApiClient(session)
                try:
                    data = await client.fetch_exchanges(isin)
                except IngApiError:
                    errors["base"] = "cannot_connect"
                else:
                    items = (data or {}).get("items") or []
                    if not items:
                        errors["base"] = "no_exchanges"
                    else:
                        self._isin = isin
                        self._items = items
                        return await self.async_step_add_instrument_select()

        schema = vol.Schema({vol.Required(CONF_ISIN): TextSelector(TextSelectorConfig(type="text"))})
        return self.async_show_form(step_id="add_instrument_isin", data_schema=schema, errors=errors)

    # ---------- Helper: Optionen + Schema bauen ----------
    def _build_select_options_and_schema(
        self,
        items: list[dict[str, Any]],
        default_ex_override: str | None = None,
        default_ccy_override: str | None = None,
        default_interval_override: int | None = None,
    ) -> tuple[list[dict[str, str]], list[dict[str, str]], vol.Schema]:
        currencies: dict[str, str] = {}
        default_exchange_code: str | None = None
        enriched: list[dict[str, Any]] = []

        for it in items:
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

        exchange_options: list[dict[str, str]] = []
        for e in enriched:
            badges: list[str] = []
            if e["is_default"]:
                badges.append("⭐")
            if e["is_realtime"]:
                badges.append("⚡")
            base = f"{e['name']} ({e['code']})" if e["name"] else e["code"]
            label = base + (" " + " ".join(badges) if badges else "")
            exchange_options.append({"value": e["code"], "label": label})

        currency_options = [
            {
                "value": sign,
                "label": f"{sign} - {name}" if name and name != sign else sign,
            }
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

    async def async_step_add_instrument_select(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}

        exchange_opts, currency_opts, schema = self._build_select_options_and_schema(
            self._items, default_ex_override=None, default_ccy_override=None, default_interval_override=None
        )

        if user_input is not None:
            ex_code = user_input[CONF_EXCHANGE_CODE]
            interval = int(user_input[CONF_UPDATE_INTERVAL])
            ccy_sign = user_input[CONF_CURRENCY_SIGN]

            selected = None
            for it in self._items:
                code = str(it.get("exchangeCode") or "")
                if code == ex_code:
                    selected = it
                    break

            if not selected:
                errors["base"] = "no_exchanges"
            else:
                ex_name = str(selected.get("exchangeName") or ex_code)

                ccy_name: str = ""
                for it in self._items:
                    sign = str(it.get("currencySign") or it.get("currencyIsoCode") or "")
                    if sign == ccy_sign:
                        ccy_name = str(it.get("currencyName") or ccy_sign)
                        break
                if not ccy_name:
                    for opt in currency_opts:
                        if opt["value"] == ccy_sign:
                            lab = opt["label"]
                            ccy_name = lab.split(" - ", 1)[1] if " - " in lab else ccy_sign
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

                await self.async_set_unique_id(f"instrument:{self._isin}:{ex_code}:{ccy_sign}")
                self._abort_if_unique_id_configured()
                title = f"{self._isin} ({ex_code} · {ccy_sign})"
                return self.async_create_entry(title=title, data=data, options=options)

        return self.async_show_form(step_id="add_instrument_select", data_schema=schema, errors=errors)

    # ---------------- Investment creation / BUY booking ---------------- #
    async def async_step_add_investment(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        depots = _existing_depots(self.hass)
        if not depots:
            return self.async_abort(reason="no_depots")

        errors: dict[str, str] = {}
        inst_entries = _existing_instruments(self.hass)
        inst_opts = [{"label": _instrument_label(e), "value": e.entry_id} for e in inst_entries]
        depot_opts = [{"label": t, "value": i} for t, i in depots.items()]

        schema = vol.Schema(
            {
                vol.Required(CONF_PARENT_ID): SelectSelector(
                    SelectSelectorConfig(options=depot_opts, mode=SelectSelectorMode.DROPDOWN)
                ),
                vol.Required("instrument_entry_id"): SelectSelector(
                    SelectSelectorConfig(options=inst_opts, mode=SelectSelectorMode.DROPDOWN)
                ),
                vol.Required("qty"): TextSelector(TextSelectorConfig(type="text")),
                vol.Required("buy_price"): TextSelector(TextSelectorConfig(type="text")),
                vol.Required("fees"): TextSelector(TextSelectorConfig(type="text")),
                vol.Required("buy_date", default=date.today().isoformat()): DateSelector(),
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
                inst_entry_id = user_input["instrument_entry_id"]
                inst_entry = next((e for e in inst_entries if e.entry_id == inst_entry_id), None)
                if not inst_entry:
                    errors["base"] = "instrument_not_found"

                if not errors:
                    isin = inst_entry.data.get(CONF_ISIN)

                    # Check if investment (depot×isin) already exists
                    existing = _find_investment_by_depot_isin(self.hass, depot_id, isin)
                    if existing:
                        # Append BUY transaction to existing investment and abort with info
                        await self.hass.services.async_call(
                            DOMAIN,
                            "transaction_add",
                            {
                                "investment_entry_id": existing.entry_id,
                                "type": "BUY",
                                "date": buy_date_raw,
                                "qty": qty,
                                "price": price,
                                "fees": fees,
                                "instrument_entry_id": inst_entry_id,
                            },
                            blocking=True,
                        )
                        return self.async_abort(reason="buy_recorded")

                    # Otherwise create a NEW investment entry with preferred instrument
                    # Include the first BUY as bootstrap_tx to be written by __init__.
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
                        },
                    }
                    title = f"{isin}"
                    await self.async_set_unique_id(f"investment:{depot_id}:{isin}")
                    self._abort_if_unique_id_configured()
                    return self.async_create_entry(title=title, data=data)

        return self.async_show_form(step_id="add_investment", data_schema=schema, errors=errors)

    # ---------------- Options flow routing (embedded) ---------------- #
    @staticmethod
    @callback
    def async_get_options_flow(entry: config_entries.ConfigEntry) -> config_entries.OptionsFlow:
        return OptionsFlowFactory(entry)


class OptionsFlowFactory(config_entries.OptionsFlow):
    """Single OptionsFlow that handles both instrument & investment options inline (no delegation)."""

    def __init__(self, entry: config_entries.ConfigEntry) -> None:
        self.entry = entry

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        etype = self.entry.data.get(ENTRY_TYPE)

        if etype == ENTRY_TYPE_INSTRUMENT:
            return await self._instrument_options(user_input)

        if etype == ENTRY_TYPE_INVESTMENT:
            return await self._investment_options(user_input)

        # Depot has no options currently
        return self.async_create_entry(title="", data={})

    # ----- INSTRUMENT options (update interval) -----
    async def _instrument_options(self, user_input: dict[str, Any] | None) -> FlowResult:
        errors: dict[str, str] = {}
        current = dict(self.entry.options or {})
        default_interval = int(current.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL))

        schema = vol.Schema(
            {
                vol.Required(CONF_UPDATE_INTERVAL, default=default_interval): NumberSelector(
                    NumberSelectorConfig(min=15, max=3600, step=5, mode=NumberSelectorMode.BOX)
                )
            }
        )

        if user_input is not None:
            interval = int(user_input[CONF_UPDATE_INTERVAL])
            return self.async_create_entry(title="", data={CONF_UPDATE_INTERVAL: interval})

        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)

    # ----- INVESTMENT options (preferred instrument) -----
    async def _investment_options(self, user_input: dict[str, Any] | None) -> FlowResult:
        errors: dict[str, str] = {}

        # Collect instruments for the same ISIN
        isin = self.entry.data.get("isin")
        inst_entries = [
            e for e in _existing_instruments(self.hass)
            if (e.data.get(CONF_ISIN) or "").upper() == (isin or "").upper()
        ]
        options = [{"label": _instrument_label(e), "value": e.entry_id} for e in inst_entries]

        # Current preferred from storage
        from . import DATA_TX_DATA, DATA_TX_STORE, SIGNAL_INVESTMENT_CHANGED
        store = self.hass.data.get(DOMAIN, {}).get(DATA_TX_DATA, {})
        rec = store.get(self.entry.entry_id) or {}
        meta = rec.get("meta") or {}
        current_pref = meta.get("instrument_entry_id_preferred")

        schema = vol.Schema(
            {
                vol.Required("instrument_entry_id_preferred", default=current_pref or (options[0]["value"] if options else "")): SelectSelector(
                    SelectSelectorConfig(options=options, mode=SelectSelectorMode.DROPDOWN)
                ),
            }
        )

        if user_input is not None:
            pref = user_input.get("instrument_entry_id_preferred")
            if pref:
                # persist to storage
                rec.setdefault("meta", {})["instrument_entry_id_preferred"] = pref
                await self.hass.data[DOMAIN][DATA_TX_STORE].async_save(store)

                # notify sensors
                from homeassistant.helpers.dispatcher import async_dispatcher_send
                async_dispatcher_send(self.hass, SIGNAL_INVESTMENT_CHANGED, self.entry.entry_id)

                return self.async_create_entry(title="", data={})

        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)
