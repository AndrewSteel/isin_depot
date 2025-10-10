from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    CONF_CURRENCY_SIGN,
    CONF_EXCHANGE_CODE,
    CONF_ISIN,
    CONF_PARENT_ID,
    DATA_TX_DATA,
    DATA_TX_STORE,
    DOMAIN,
    ENTRY_TYPE,
    ENTRY_TYPE_DEPOT,
    ENTRY_TYPE_INSTRUMENT,
    ENTRY_TYPE_INVESTMENT,
    SIGNAL_INVESTMENT_CHANGED,
)
from .coordinator import get_coordinator_for_instrument  # async factory
from .helpers_storage import InitialLot

_LOGGER = logging.getLogger(__name__)

# ------------------------- small helpers -------------------------


def _get_depot_title(hass: HomeAssistant, depot_id: str | None) -> str:
    """Return a human-friendly depot title."""
    if not depot_id:
        return "Depot"
    entry = hass.config_entries.async_get_entry(depot_id)
    return (entry.title if entry else "Depot") or "Depot"


def _matching_instruments(hass: HomeAssistant, isin: str) -> list[ConfigEntry]:
    """Find instrument entries that match an ISIN."""
    out: list[ConfigEntry] = []
    isin_u = (isin or "").upper()
    for e in hass.config_entries.async_entries(DOMAIN):
        if e.data.get(ENTRY_TYPE) == ENTRY_TYPE_INSTRUMENT:
            if (e.data.get(CONF_ISIN) or "").upper() == isin_u:
                out.append(e)
    return out


def _preferred_instrument_id(store: dict, inv_entry_id: str) -> str | None:
    """Read preferred instrument id from storage meta for a given investment."""
    rec = store.get(inv_entry_id) or {}
    meta = rec.get("meta") or {}
    return meta.get("instrument_entry_id_preferred")


def _label_for_instrument(e: ConfigEntry) -> str:
    """Build a short label for an instrument entry."""
    isin = e.data.get(CONF_ISIN) or "—"
    ex = e.data.get(CONF_EXCHANGE_CODE) or "—"
    cur = e.data.get(CONF_CURRENCY_SIGN) or "—"
    return f"{isin} · {ex} · {cur}"


def _sorted_txs(rec: dict) -> list[dict]:
    """Return transactions sorted by date string."""
    txs = list(rec.get("transactions") or [])
    try:
        txs.sort(key=lambda t: str(t.get("date") or ""))
    except Exception:
        pass
    return txs


def _flt(x: Any, default: float = 0.0) -> float:
    """Convert to float with safe default."""
    try:
        if x is None:
            return default
        return float(x)
    except (TypeError, ValueError):
        return default


# ------------------------- position calculation (reused) -------------------------


@dataclass
class PositionCalc:
    remaining_qty: float
    market_price: float
    market_value: float
    realized_pnl: float
    dividends_total: float
    fees_total: float


def _fifo_realized_pnl_and_remaining(txs: list[dict]) -> tuple[float, float]:
    """
    Process transactions in chronological order.

    BUY/REINVEST -> add lot (qty at price). SPLIT adjusts all lot qty by factor.
    SELL -> match against lots FIFO to compute realized pnl (exclude fees).
    Returns (realized_pnl, remaining_qty).
    """
    lots: list[tuple[float, float]] = []  # (qty, unit_cost)
    realized = 0.0
    for tx in txs:
        t = str(tx.get("type") or "").upper()
        if t in ("BUY", "REINVEST"):
            qty = max(0.0, _flt(tx.get("qty")))
            price = _flt(tx.get("price"))
            if qty > 0.0:
                lots.append((qty, price))
        elif t == "SELL":
            sell_qty = max(0.0, _flt(tx.get("qty")))
            sell_price = _flt(tx.get("price"))
            if sell_qty <= 0.0:
                continue
            q = sell_qty
            i = 0
            while q > 1e-12 and i < len(lots):
                lot_qty, lot_cost = lots[i]
                take = min(q, lot_qty)
                realized += (sell_price - lot_cost) * take
                lot_qty -= take
                q -= take
                if lot_qty <= 1e-12:
                    lots.pop(i)
                else:
                    lots[i] = (lot_qty, lot_cost)
                    i += 1
        elif t == "SPLIT":
            factor = _flt(tx.get("factor"))
            if factor <= 0.0:
                num = _flt(tx.get("numerator"))
                den = _flt(tx.get("denominator"))
                factor = (num / den) if (num > 0 and den > 0) else 0.0
            if factor > 0.0 and lots:
                lots = [(qty * factor, cost) for (qty, cost) in lots]
        # DIVIDEND/FEE: no qty impact
    remaining_qty = sum(q for q, _ in lots)
    return realized, remaining_qty


def _calc_position(rec: dict, current_price: float) -> PositionCalc:
    """Compute position aggregates for a record and a current price."""
    # Start with transactions; prepend Initial-Lot als synthetische BUY
    txs = _sorted_txs(rec)

    il = rec.get("initial_lot") or {}
    il_qty = _flt(il.get("qty"))
    il_price = _flt(il.get("price"))
    il_fees = _flt(il.get("fees"))
    if il_qty > 0.0:
        # Leere date → sortiert lexikographisch ganz vorne
        txs = [
            {
                "type": "BUY",
                "date": "",
                "qty": il_qty,
                "price": il_price,
                "fees": il_fees,
            }
        ] + txs

    realized_pnl, remaining_qty = _fifo_realized_pnl_and_remaining(txs)

    # Sum dividends (DIVIDEND gross; also REINVEST.gross if provided)
    dividends_total = 0.0
    for tx in txs:
        t = str(tx.get("type") or "").upper()
        if t == "DIVIDEND" or t == "REINVEST":
            dividends_total += _flt(tx.get("gross"))

    # Sum all fees (any tx.fees) – inkludiert Initial-Lot-Fees via synthetische BUY
    fees_total = sum(_flt(tx.get("fees")) for tx in txs)

    market_value = remaining_qty * max(0.0, current_price)
    return PositionCalc(
        remaining_qty=remaining_qty,
        market_price=max(0.0, current_price),
        market_value=market_value,
        realized_pnl=realized_pnl,
        dividends_total=dividends_total,
        fees_total=fees_total,
    )


# ------------------------- platform setup -------------------------


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Create sensors for instrument, depot and investment entries."""
    etype = entry.data.get(ENTRY_TYPE)

    # Beim ersten Setup eines Investments: bootstrap_tx → Store (Initial-Lot + preferred instrument)
    if etype == ENTRY_TYPE_INVESTMENT:
        store = hass.data.get(DOMAIN, {}).get(DATA_TX_STORE)
        if store and not store.get_raw(entry.entry_id):
            boot = entry.data.get("bootstrap_tx") or {}
            qty = boot.get("qty") or 0.0
            price = boot.get("price") or 0.0
            fees = boot.get("fees") or 0.0
            buy_date = boot.get("date") or ""
            if any([qty, price, fees, buy_date]):
                lot = InitialLot(
                    qty=float(qty or 0.0),
                    price=float(price or 0.0),
                    fees=float(fees or 0.0),
                    buy_date=str(buy_date or ""),
                )
                store.set_initial_lot(entry.entry_id, lot)
                # preferred instrument in meta setzen
                inst_pref = entry.data.get("instrument_entry_id_preferred") or boot.get(
                    "instrument_entry_id"
                )
                rec = store.get_raw(entry.entry_id)
                if inst_pref and rec is not None:
                    rec.setdefault("meta", {})["instrument_entry_id_preferred"] = (
                        inst_pref
                    )
                await store.async_save()

    entities: list[SensorEntity] = []

    if etype == ENTRY_TYPE_INSTRUMENT:
        entities.append(InstrumentPriceSensor(hass, entry))

    elif etype == ENTRY_TYPE_DEPOT:
        entities.append(DepotMarketValueSensor(hass, entry))
        entities.append(DepotTotalValueSensor(hass, entry))

    elif etype == ENTRY_TYPE_INVESTMENT:
        entities.append(InvestmentMarketValueSensor(hass, entry))
        entities.append(InvestmentTotalValueSensor(hass, entry))

    if entities:
        async_add_entities(entities)


# ------------------------- investment sensors -------------------------


class _InvestmentBase(SensorEntity):
    """Base class for investment value sensors."""

    _attr_should_poll = False
    _attr_icon = "mdi:cash"  # default; overridden in subclasses

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, kind: str) -> None:
        self.hass = hass
        self.entry = entry
        self.kind = kind  # "market" or "total"
        self._unsub: callable | None = None

        isin = entry.data.get(CONF_ISIN) or entry.data.get("isin") or "—"
        depot_id = entry.data.get(CONF_PARENT_ID)
        depot = _get_depot_title(hass, depot_id)

        # Entity name starts with depot for better grouping/sorting.
        base = f"{depot} {isin} {'market value' if kind == 'market' else 'total value'}"
        self._attr_name = base
        self._attr_unique_id = f"{entry.entry_id}_{kind}_value"

        # Attach to the depot device (no dedicated investment device).
        self._device_info = DeviceInfo(
            identifiers={(DOMAIN, f"depot:{depot_id}")}
            if depot_id
            else {(DOMAIN, "depot:unknown")},
            manufacturer="isin_depot",
            model="Depot",
            name=depot,
        )

        self._state: float | None = None
        self._attrs: dict[str, Any] = {}

    @property
    def device_info(self) -> DeviceInfo:
        return self._device_info

    @property
    def native_value(self) -> float | None:
        return self._state

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self._attrs

    # ---- price source helpers ----

    def _coordinator_from_registry(self, instrument_entry_id: str | None):
        """Lookup (synchronously) the coordinator in hass.data registry."""
        if not instrument_entry_id:
            return None
        return (
            self.hass.data.get(DOMAIN, {})
            .get("coordinators", {})
            .get(f"instrument:{instrument_entry_id}")
        )

    def _current_price_and_source(self) -> tuple[float, str | None, str | None]:
        """Return (price, instrument_entry_id_used, instrument_label). Never awaits."""
        store = self.hass.data.get(DOMAIN, {}).get(DATA_TX_DATA, {})
        inv_id = self.entry.entry_id
        pref_id = _preferred_instrument_id(store, inv_id)

        instrument: ConfigEntry | None = None
        if pref_id:
            instrument = self.hass.config_entries.async_get_entry(pref_id)

        if instrument is None:
            # Fallback: first instrument matching ISIN
            isin = self.entry.data.get("isin") or self.entry.data.get(CONF_ISIN) or ""
            candidates = _matching_instruments(self.hass, isin)
            instrument = candidates[0] if candidates else None

        label = _label_for_instrument(instrument) if instrument else None
        inst_id = instrument.entry_id if instrument else None

        price = 0.0
        if instrument:
            coord = self._coordinator_from_registry(instrument.entry_id)
            if coord and getattr(coord, "price", None) is not None:
                try:
                    price = float(coord.price)
                except Exception:
                    price = 0.0

        return price, inst_id, label

    def _compute(self) -> None:
        """Recompute state and attributes."""
        price, inst_id, inst_label = self._current_price_and_source()

        store = self.hass.data.get(DOMAIN, {}).get(DATA_TX_DATA, {})
        rec = store.get(self.entry.entry_id) or {"transactions": [], "meta": {}}

        pos = _calc_position(rec, price)

        if self.kind == "market":
            self._state = round(pos.market_value, 2)
        else:
            total_value = (
                pos.market_value
                + pos.realized_pnl
                + pos.dividends_total
                - pos.fees_total
            )
            self._state = round(total_value, 2)

        # Attributes for visibility
        isin = self.entry.data.get("isin") or self.entry.data.get(CONF_ISIN) or "—"
        depot_id = self.entry.data.get(CONF_PARENT_ID)
        depot = _get_depot_title(self.hass, depot_id)

        self._attrs = {
            "isin": isin,
            "depot": depot,
            "remaining_qty": round(pos.remaining_qty, 6),
            "price": round(pos.market_price, 6),
            "preferred_instrument": inst_id,
            "preferred_instrument_label": inst_label,
            "realized_pnl": round(pos.realized_pnl, 2),
            "dividends_total": round(pos.dividends_total, 2),
            "fees_total": round(pos.fees_total, 2),
        }

    async def _ensure_coordinator_ready(self) -> None:
        """Ensure a coordinator exists for current preferred (or fallback) instrument."""
        store = self.hass.data.get(DOMAIN, {}).get(DATA_TX_DATA, {})
        inv_id = self.entry.entry_id
        pref_id = _preferred_instrument_id(store, inv_id)

        inst_id: str | None = None
        if pref_id:
            inst_id = pref_id
        else:
            isin = self.entry.data.get("isin") or self.entry.data.get(CONF_ISIN) or ""
            candidates = _matching_instruments(self.hass, isin)
            inst_id = candidates[0].entry_id if candidates else None

        if inst_id:
            await get_coordinator_for_instrument(self.hass, inst_id)

    async def async_added_to_hass(self) -> None:
        # Make sure coordinator exists (async) and compute once
        await self._ensure_coordinator_ready()
        self._compute()

        @callback
        def _on_investment_changed(_changed_id: str) -> None:
            self._compute()
            self.async_write_ha_state()

        # Listen to investment changes (transactions/preferences)
        self._unsub = async_dispatcher_connect(
            self.hass, SIGNAL_INVESTMENT_CHANGED, _on_investment_changed
        )

        # Listen to price updates of the instrument we actually use (preferred or fallback)
        price, inst_id, _ = self._current_price_and_source()
        if inst_id:
            coord = self._coordinator_from_registry(inst_id)
            if coord:
                coord.async_add_listener(self._on_price_update)

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub:
            try:
                self._unsub()
            except Exception:
                pass
            self._unsub = None

        # Detach from coordinator (synchronous lookup) for whichever instrument was used
        _, inst_id, _ = self._current_price_and_source()
        if inst_id:
            coord = self._coordinator_from_registry(inst_id)
            if coord:
                try:
                    coord.async_remove_listener(self._on_price_update)
                except Exception:
                    pass

    @callback
    def _on_price_update(self) -> None:
        self._compute()
        self.async_write_ha_state()


class InvestmentMarketValueSensor(_InvestmentBase):
    """Current market value sensor."""

    _attr_icon = "mdi:cash"

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, entry, kind="market")


class InvestmentTotalValueSensor(_InvestmentBase):
    """Total value sensor: market + realized + dividends - fees."""

    _attr_icon = "mdi:cash-multiple"

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, entry, kind="total")


# ------------------------- instrument price sensor -------------------------


class InstrumentPriceSensor(SensorEntity):
    """Live price sensor for a single instrument config entry."""

    _attr_should_poll = False
    _attr_icon = "mdi:chart-line"

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self._unsub: callable | None = None

        isin = entry.data.get(CONF_ISIN) or "—"
        ex = entry.data.get(CONF_EXCHANGE_CODE) or "—"
        ccy = entry.data.get(CONF_CURRENCY_SIGN) or "—"

        # Device name without localized prefix (correction requested)
        device_name = f"{isin} ({ex} · {ccy})"

        self._attr_name = f"{isin} ({ex} · {ccy}) price"
        self._attr_unique_id = f"{entry.entry_id}_price"

        # Dedicated instrument device
        self._device_info = DeviceInfo(
            identifiers={(DOMAIN, f"instrument:{entry.entry_id}")},
            manufacturer="isin_depot",
            model="Instrument",
            name=device_name,
        )

        self._state: float | None = None
        self._attrs: dict[str, Any] = {}

    @property
    def device_info(self) -> DeviceInfo:
        return self._device_info

    @property
    def native_value(self) -> float | None:
        return self._state

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """
        Rich attributes for user dashboards/graphs.

        Based on coordinator data and the selected exchange/currency from the config
        entry. We avoid duplicate flat fields; selection objects carry code/sign + name.
        """
        # Pull latest dict from coordinator (may be None on first tick)
        coord = (
            self.hass.data.get(DOMAIN, {})
            .get("coordinators", {})
            .get(f"instrument:{self.entry.entry_id}")
        )
        d = getattr(coord, "data", None) or {}

        # Selected exchange/currency come from the entry config
        ccy_sign = d.get("currencySign")
        ex_code = d.get("exchangeCode")
        ex_name = None
        ex_id = None
        ccy_id = None
        # Iterate over exchanges
        for exchange in d.get("exchanges", []):
            if exchange.get("exchangeCode") == ex_code:
                ex_name = exchange.get("exchangeName")
                ex_id = exchange.get("exchangeId")
                ccy_id = exchange.get("currencyId")
                break

        # ING header payload commonly carries these (if available)
        attrs: dict[str, Any] = {
            "name": d.get("name"),
            "isin": d.get("isin") or self.entry.data.get(CONF_ISIN),
            "price_change_date": d.get("priceChangeDate"),
            "additional_meta": d.get("additionalMetaInformation"),
            "selected_currency": {
                "sign": ccy_sign,
                "id": ccy_id,
            },
            "selected_exchange": {
                "code": ex_code,
                "name": ex_name,
                "id": ex_id,
            },
        }
        # Filter out empty dicts if nothing is set
        if not any(attrs["selected_currency"].values()):
            attrs["selected_currency"] = None
        if not any(attrs["selected_exchange"].values()):
            attrs["selected_exchange"] = None

        return attrs

    async def async_added_to_hass(self) -> None:
        # Create/obtain coordinator and subscribe
        coord = await get_coordinator_for_instrument(self.hass, self.entry.entry_id)
        if coord:
            # Read initial state from registered coordinator
            self._update_from_registry()
            coord.async_add_listener(self._on_price_update)

    async def async_will_remove_from_hass(self) -> None:
        # Detach listener using registry lookup (no await)
        coord = (
            self.hass.data.get(DOMAIN, {})
            .get("coordinators", {})
            .get(f"instrument:{self.entry.entry_id}")
        )
        if coord:
            try:
                coord.async_remove_listener(self._on_price_update)
            except Exception:
                pass

    @callback
    def _on_price_update(self) -> None:
        self._update_from_registry()
        self.async_write_ha_state()

    def _update_from_registry(self) -> None:
        coord = (
            self.hass.data.get(DOMAIN, {})
            .get("coordinators", {})
            .get(f"instrument:{self.entry.entry_id}")
        )
        price = 0.0
        if coord and getattr(coord, "price", None) is not None:
            try:
                price = float(coord.price)
            except Exception:
                price = 0.0
        self._state = round(price, 6)
        # attributes are computed on access; no need to mutate here


# ------------------------- depot aggregate sensors -------------------------


class _DepotBase(SensorEntity):
    """Base class for depot aggregate sensors."""

    _attr_should_poll = False

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, kind: str) -> None:
        self.hass = hass
        self.entry = entry
        self.kind = kind  # "market" or "total"

        depot = entry.title or "Depot"
        if kind == "market":
            self._attr_icon = "mdi:briefcase-variant"
        else:
            self._attr_icon = "mdi:briefcase-variant-outline"

        self._attr_name = f"{depot} {'portfolio market value' if kind == 'market' else 'portfolio total value'}"
        self._attr_unique_id = f"{entry.entry_id}_depot_{kind}"

        self._device_info = DeviceInfo(
            identifiers={(DOMAIN, f"depot:{entry.entry_id}")},
            manufacturer="isin_depot",
            model="Depot",
            name=depot,
        )
        self._state: float | None = None
        self._attrs: dict[str, Any] = {}

        self._unsub_signal: callable | None = None
        self._subscribed_inst_ids: set[str] = set()

    @property
    def device_info(self) -> DeviceInfo:
        return self._device_info

    @property
    def native_value(self) -> float | None:
        return self._state

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self._attrs

    # ---- price listeners management ----

    async def _ensure_price_listeners(self) -> None:
        """
        Create coordinators for all instruments in this depot and subscribe to their updates.
        """
        store = self.hass.data.get(DOMAIN, {}).get(DATA_TX_DATA, {})
        # collect target instrument ids
        target_ids: set[str] = set()

        for e in self.hass.config_entries.async_entries(DOMAIN):
            if e.data.get(ENTRY_TYPE) != ENTRY_TYPE_INVESTMENT:
                continue
            if e.data.get(CONF_PARENT_ID) != self.entry.entry_id:
                continue

            inv_id = e.entry_id
            pref_id = _preferred_instrument_id(store, inv_id)
            if pref_id:
                target_ids.add(pref_id)
                continue

            isin = (e.data.get("isin") or "").upper()
            cand = _matching_instruments(self.hass, isin)
            if cand:
                target_ids.add(cand[0].entry_id)

        # unsubscribe removed instruments
        for old_id in list(self._subscribed_inst_ids):
            if old_id not in target_ids:
                coord = (
                    self.hass.data.get(DOMAIN, {})
                    .get("coordinators", {})
                    .get(f"instrument:{old_id}")
                )
                if coord:
                    try:
                        coord.async_remove_listener(self._on_price_update)
                    except Exception:
                        pass
                self._subscribed_inst_ids.discard(old_id)

        # ensure coordinators and subscribe new ones
        for inst_id in target_ids:
            if inst_id in self._subscribed_inst_ids:
                continue
            coord = await get_coordinator_for_instrument(self.hass, inst_id)
            if coord:
                coord.async_add_listener(self._on_price_update)
                self._subscribed_inst_ids.add(inst_id)

    def _coordinator_from_registry(self, instrument_entry_id: str | None):
        if not instrument_entry_id:
            return None
        return (
            self.hass.data.get(DOMAIN, {})
            .get("coordinators", {})
            .get(f"instrument:{instrument_entry_id}")
        )

    def _current_price_for_investment(self, inv_entry: ConfigEntry) -> float:
        """Resolve current price via preferred instrument (or first matching by ISIN). No await here."""
        store = self.hass.data.get(DOMAIN, {}).get(DATA_TX_DATA, {})
        pref_id = _preferred_instrument_id(store, inv_entry.entry_id)

        instrument: ConfigEntry | None = None
        if pref_id:
            instrument = self.hass.config_entries.async_get_entry(pref_id)
        if instrument is None:
            isin = (inv_entry.data.get("isin") or "").upper()
            cand = _matching_instruments(self.hass, isin)
            instrument = cand[0] if cand else None

        if not instrument:
            return 0.0

        coord = self._coordinator_from_registry(instrument.entry_id)
        if not coord:
            return 0.0
        try:
            return float(coord.price or 0.0)
        except Exception:
            return 0.0

    def _compute(self) -> None:
        """Aggregate all investments of this depot into market/total values."""
        # find investments under this depot
        investments: list[ConfigEntry] = []
        for e in self.hass.config_entries.async_entries(DOMAIN):
            if (
                e.data.get(ENTRY_TYPE) == ENTRY_TYPE_INVESTMENT
                and e.data.get(CONF_PARENT_ID) == self.entry.entry_id
            ):
                investments.append(e)

        store = self.hass.data.get(DOMAIN, {}).get(DATA_TX_DATA, {})

        market_sum = 0.0
        total_sum = 0.0
        details: list[dict] = []

        for inv in investments:
            rec = store.get(inv.entry_id) or {"transactions": [], "meta": {}}
            price = self._current_price_for_investment(inv)
            pos = _calc_position(rec, price)

            mv = pos.market_value
            tv = (
                pos.market_value
                + pos.realized_pnl
                + pos.dividends_total
                - pos.fees_total
            )
            market_sum += mv
            total_sum += tv

            details.append(
                {
                    "investment_entry_id": inv.entry_id,
                    "isin": inv.data.get("isin"),
                    "market_value": round(mv, 2),
                    "total_value": round(tv, 2),
                    "remaining_qty": round(pos.remaining_qty, 6),
                    "price": round(pos.market_price, 6),
                }
            )

        self._state = round(market_sum if self.kind == "market" else total_sum, 2)
        self._attrs = {"investments": details, "count": len(details)}

    async def async_added_to_hass(self) -> None:
        # ensure price coordinators/listeners exist, then compute
        await self._ensure_price_listeners()
        self._compute()

        @callback
        def _on_any_investment_changed(_changed_id: str) -> None:
            # refresh listeners and recompute
            self.hass.async_create_task(self._ensure_price_listeners())
            self._compute()
            self.async_write_ha_state()

        # listen to any investment change
        self._unsub_signal = async_dispatcher_connect(
            self.hass, SIGNAL_INVESTMENT_CHANGED, _on_any_investment_changed
        )

    async def async_will_remove_from_hass(self) -> None:
        if self._unsub_signal:
            try:
                self._unsub_signal()
            except Exception:
                pass
            self._unsub_signal = None

        # unsubscribe all instrument listeners
        for inst_id in list(self._subscribed_inst_ids):
            coord = (
                self.hass.data.get(DOMAIN, {})
                .get("coordinators", {})
                .get(f"instrument:{inst_id}")
            )
            if coord:
                try:
                    coord.async_remove_listener(self._on_price_update)
                except Exception:
                    pass
            self._subscribed_inst_ids.discard(inst_id)

    @callback
    def _on_price_update(self) -> None:
        self._compute()
        self.async_write_ha_state()


class DepotMarketValueSensor(_DepotBase):
    """Aggregated market value of all investments in the depot."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, entry, kind="market")


class DepotTotalValueSensor(_DepotBase):
    """Aggregated total value (market + realized + dividends − fees) of the depot."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, entry, kind="total")
