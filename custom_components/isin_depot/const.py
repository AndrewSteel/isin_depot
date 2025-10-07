from __future__ import annotations

DOMAIN = "isin_depot"
PLATFORMS = ["sensor"]

# Common fields
CONF_NAME = "name"
CONF_CURRENCY = "currency"
CONF_ISIN = "isin"
CONF_PARENT_ID = "parent_id"  # depot config_entry_id (for investments)

# Instrument selection (global)
CONF_EXCHANGE_CODE = "exchange_code"
CONF_EXCHANGE_NAME = "exchange_name"
CONF_EXCHANGE_ID = "exchange_id"
CONF_CURRENCY_SIGN = "currency_sign"
CONF_CURRENCY_NAME = "currency_name"
CONF_CURRENCY_ID = "currency_id"
CONF_UPDATE_INTERVAL = "update_interval"

# Investment fields
CONF_QTY = "quantity"
CONF_BUY_PRICE = "buy_price"
CONF_BUY_DATE = "buy_date"
CONF_FEES = "fees"
CONF_INSTRUMENT_ENTRY_ID = "instrument_entry_id"  # link to selected instrument entry

ISIN_LENGTH = 12

# Entry typing
ENTRY_TYPE = "entry_type"  # "depot" | "instrument" | "investment"
ENTRY_TYPE_DEPOT = "depot"
ENTRY_TYPE_INSTRUMENT = "instrument"  # GLOBAL (not under a depot)
ENTRY_TYPE_INVESTMENT = "investment"  # Belongs to a depot

# hass.data keys
DATA_ENTRIES = "entries"
DATA_ENTITIES = "entities"
DATA_DEPOT_INVESTMENTS = (
    "depot_investments"  # depot_entry_id -> set(investment_entry_ids)
)
DATA_STORE = "store"  # entry_id -> dict (coordinator, etc.)

# Storage + transactions (zentralisiert)
DATA_TX_STORE = "tx_store"  # DepotStore-Wrapper (lesen/schreiben, async_save)
DATA_TX_DATA = (
    "tx_data"  # Plain-Dict-Referenz auf den geladenen Speicher (read-only für Sensoren)
)

# Dispatcher signals (zentralisiert)
SIGNAL_INSTRUMENTS_CHANGED = f"{DOMAIN}_instruments_changed"  # membership/value changed
SIGNAL_INSTRUMENT_VALUE_CHANGED = (
    f"{DOMAIN}_instrument_value_changed"  # instrument price changed
)
SIGNAL_INVESTMENT_CHANGED = f"{DOMAIN}_investment_changed"  # Investment-Daten geändert
SIGNAL_DEPOT_CHANGED = f"{DOMAIN}_depot_changed"  # Depot-Aggregat geändert

# --- Quotes & polling ---
# User-chosen default polling (seconds) if no market-hour control applies
DEFAULT_UPDATE_INTERVAL = 60

# Dynamic intervals when market hours are defined for the selected exchange
OPEN_UPDATE_INTERVAL = 60  # poll fast when market open
CLOSED_UPDATE_INTERVAL = (
    15 * 60
)  # poll slow when market closed (and skip network fetch)

# ING API endpoints
BASE_URL = "https://component-api.wertpapiere.ing.de/api/v1/"
EXCHANGES_EP = "components/exchanges/{isin}"
INSTRUMENT_HEADER_EP = "components-ng/instrumentheader/{isin}"
