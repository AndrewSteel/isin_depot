from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

# -----------------------------
# Public constants (imported elsewhere)
# -----------------------------
STORAGE_KEY = "isin_depot.transactions"

# Default-Zielversion (wird ggf. zur gespeicherten Version „umgeschaltet“)
DEFAULT_STORAGE_VERSION = 2
DEFAULT_STORAGE_MINOR = 0


# -----------------------------
# Data classes
# -----------------------------
@dataclass
class InitialLot:
    qty: float
    price: float
    fees: float
    buy_date: str  # ISO date (YYYY-MM-DD) or empty string


@dataclass
class Transaction:
    type: str
    date: str
    qty: float | None = None
    price: float | None = None
    gross: float | None = None
    fees: float | None = None
    note: str | None = None
    ext_id: str | None = None
    # split support (optional)
    factor: float | None = None
    numerator: float | None = None
    denominator: float | None = None


# -----------------------------
# Helpers
# -----------------------------
def _flt(x: Any, default: float = 0.0) -> float:
    try:
        if x is None:
            return default
        return float(x)
    except (TypeError, ValueError):
        return default


def _norm_iso_date(s: Any) -> str:
    # config_flow validiert bereits – hier nur sanft normalisieren
    return str(s or "")


def _ensure_record_shape(rec: dict) -> dict:
    """
    Normalisiere einen Investment-Record auf:
      {
        "initial_lot": {"qty":0.0,"price":0.0,"fees":0.0,"buy_date":""},
        "transactions": [],
        "meta": {}
      }
    """
    if not isinstance(rec, dict):
        rec = {}

    initial = rec.get("initial_lot") or {}
    if not isinstance(initial, dict):
        initial = {}

    transactions = rec.get("transactions") or []
    if not isinstance(transactions, list):
        transactions = []

    meta = rec.get("meta") or {}
    if not isinstance(meta, dict):
        meta = {}

    # Typen erzwingen
    initial_lot = {
        "qty": _flt(initial.get("qty")),
        "price": _flt(initial.get("price")),
        "fees": _flt(initial.get("fees")),
        "buy_date": _norm_iso_date(initial.get("buy_date")),
    }

    norm_txs: list[dict] = []
    for t in transactions:
        if not isinstance(t, dict):
            continue
        tx = {
            "type": str(t.get("type") or "").upper(),
            "date": _norm_iso_date(t.get("date")),
        }
        # optionale numerische Felder
        for k in (
            "qty",
            "price",
            "gross",
            "fees",
            "factor",
            "numerator",
            "denominator",
        ):
            if t.get(k) is not None:
                tx[k] = _flt(t.get(k))
        # optionale Strings
        for k in ("note", "ext_id"):
            if t.get(k) is not None:
                tx[k] = str(t.get(k))
        # REINVEST-Komfort: gross ableiten, wenn qty+price vorhanden
        if tx.get("type") == "REINVEST" and tx.get("gross") is None:
            q = _flt(tx.get("qty"))
            p = _flt(tx.get("price"))
            if q > 0.0 and p > 0.0:
                tx["gross"] = q * p
        norm_txs.append(tx)

    return {
        "initial_lot": initial_lot,
        "transactions": norm_txs,
        "meta": meta,
    }


def _normalize_store_data(raw: Any) -> dict:
    """
    Normalisiere den kompletten Payload auf:
      {
        "version": int,
        "minor_version": int,
        "data": { investment_entry_id: record, ... }
      }

    Unterstützt sowohl bereits „verpackte“ Envelopes als auch „rohe“ Dicts.
    """
    # Fall A: schon ein Envelope
    if isinstance(raw, dict) and "data" in raw and "version" in raw:
        data = raw.get("data") or {}
        out: dict = {}
        for k, v in data.items():
            out[str(k)] = _ensure_record_shape(v)
        return {
            "version": int(raw.get("version", DEFAULT_STORAGE_VERSION)),
            "minor_version": int(raw.get("minor_version", DEFAULT_STORAGE_MINOR)),
            "data": out,
        }

    # Fall B: rohes Mapping direkt als Datenbestand
    if isinstance(raw, dict):
        out: dict = {}
        for k, v in raw.items():
            out[str(k)] = _ensure_record_shape(v)
        return {
            "version": DEFAULT_STORAGE_VERSION,
            "minor_version": DEFAULT_STORAGE_MINOR,
            "data": out,
        }

    # Fall C: leer / None
    return {
        "version": DEFAULT_STORAGE_VERSION,
        "minor_version": DEFAULT_STORAGE_MINOR,
        "data": {},
    }


# -----------------------------
# The store wrapper
# -----------------------------
class DepotStore:
    """
    Wrapper um Home Assistant Store mit einer normalisierten In-Memory-Struktur
    und robuster Versions-Erkennung, damit keine Migration nötig ist.
    """

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        # Start mit Default-Version; wir passen diese ggf. nach dem ersten erfolgreichen Load an.
        self._version = DEFAULT_STORAGE_VERSION
        self._minor = DEFAULT_STORAGE_MINOR
        self._store = Store(
            hass=hass,
            version=self._version,
            key=STORAGE_KEY,
            private=True,
            minor_version=self._minor,
        )
        self._data: dict[str, dict] = {}

    # --- lifecycle ---

    async def _try_load_with(self, version: int, minor: int) -> dict | None:
        """Versuche mit einer bestimmten Version zu laden und liefere den normalisierten Envelope."""
        tmp_store = Store(
            hass=self.hass,
            version=version,
            key=STORAGE_KEY,
            private=True,
            minor_version=minor,
        )
        persisted = await tmp_store.async_load()
        # Erfolg: normalisieren und erkannte Version übernehmen
        env = _normalize_store_data(persisted)
        # Wenn ein Envelope eine explizite Version enthält, nutzen wir diese
        detected_version = int(env.get("version", version))
        detected_minor = int(env.get("minor_version", minor))
        self._version = detected_version
        self._minor = detected_minor
        # Primären Store auf die erkannte Version umschalten
        self._store = Store(
            hass=self.hass,
            version=self._version,
            key=STORAGE_KEY,
            private=True,
            minor_version=self._minor,
        )
        return env

    async def async_load(self) -> None:
        """Daten laden; bei Versionskonflikt automatisch passende Version erkennen."""
        # 1) Direkter Versuch mit Default
        try:
            env = await self._try_load_with(self._version, self._minor)
        except NotImplementedError:
            env = None

        # 2) Fallbacks bei Versionszwist: probiere ein paar häufige Varianten
        if env is None:
            for cand_version in (2, 1, 0):
                try:
                    env = await self._try_load_with(cand_version, 0)
                    break
                except NotImplementedError:
                    env = None

        # 3) Wenn immer noch nichts: leeres Envelope mit aktueller Version
        if env is None:
            env = {
                "version": self._version,
                "minor_version": self._minor,
                "data": {},
            }

        # Nur den 'data'-Teil im Speicher halten
        self._data = env.get("data") or {}

    async def async_save(self) -> None:
        """In-Memory-Daten mit der erkannten Version persistieren (keine Migration)."""
        payload = {
            "version": self._version,
            "minor_version": self._minor,
            "data": self._data,
        }
        await self._store.async_save(payload)

    # --- raw accessors ---

    def get_raw(self, investment_entry_id: str) -> dict | None:
        return self._data.get(investment_entry_id)

    def _ensure_investment_record(self, investment_entry_id: str) -> dict:
        rec = self._data.get(investment_entry_id)
        if rec is None:
            rec = _ensure_record_shape({})
            self._data[investment_entry_id] = rec
        return rec

    # --- initial lot ---

    def get_initial_lot(self, investment_entry_id: str) -> InitialLot | None:
        rec = self._data.get(investment_entry_id)
        if not rec:
            return None
        il = rec.get("initial_lot") or {}
        return InitialLot(
            qty=_flt(il.get("qty")),
            price=_flt(il.get("price")),
            fees=_flt(il.get("fees")),
            buy_date=_norm_iso_date(il.get("buy_date")),
        )

    def set_initial_lot(self, investment_entry_id: str, lot: InitialLot) -> None:
        rec = self._ensure_investment_record(investment_entry_id)
        rec["initial_lot"] = {
            "qty": _flt(lot.qty),
            "price": _flt(lot.price),
            "fees": _flt(lot.fees),
            "buy_date": _norm_iso_date(lot.buy_date),
        }

    # --- transactions ---

    def add_transaction(self, investment_entry_id: str, tx: Transaction) -> None:
        rec = self._ensure_investment_record(investment_entry_id)
        t: dict[str, Any] = {
            "type": str(tx.type or "").upper(),
            "date": _norm_iso_date(tx.date),
        }
        # optionale numerische Felder
        if tx.qty is not None:
            t["qty"] = _flt(tx.qty)
        if tx.price is not None:
            t["price"] = _flt(tx.price)
        if tx.gross is not None:
            t["gross"] = _flt(tx.gross)
        if tx.fees is not None:
            t["fees"] = _flt(tx.fees)
        if tx.factor is not None:
            t["factor"] = _flt(tx.factor)
        if tx.numerator is not None:
            t["numerator"] = _flt(tx.numerator)
        if tx.denominator is not None:
            t["denominator"] = _flt(tx.denominator)
        # optionale Strings
        if tx.note is not None:
            t["note"] = str(tx.note)
        if tx.ext_id is not None:
            t["ext_id"] = str(tx.ext_id)

        # REINVEST.gross ableiten, wenn qty/price da, gross fehlt
        if t["type"] == "REINVEST" and "gross" not in t:
            q = _flt(t.get("qty"))
            p = _flt(t.get("price"))
            if q > 0.0 and p > 0.0:
                t["gross"] = q * p

        rec.setdefault("transactions", []).append(t)

    def clear_investment(self, investment_entry_id: str) -> None:
        self._data.pop(investment_entry_id, None)
