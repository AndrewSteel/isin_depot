from __future__ import annotations

from dataclasses import dataclass
from http import HTTPStatus
from typing import Any

from aiohttp import ClientError, ClientSession

from .const import BASE_URL, EXCHANGES_EP, INSTRUMENT_HEADER_EP


@dataclass(slots=True)
class IngApiError(Exception):
    """Exception raised for errors returned by the ING API."""

    status: int | None = None
    url: str | None = None
    note: str | None = None
    body_preview: str | None = None

    def __str__(self) -> str:
        """Return a string representation of the IngApiError."""
        parts: list[str] = []
        if self.note:
            parts.append(self.note)
        if self.status is not None:
            parts.append(f"HTTP {self.status}")
        if self.url:
            parts.append(f"for {self.url}")
        if self.body_preview:
            parts.append(f": {self.body_preview[:200]}")
        return " ".join(parts) if parts else "ING API error"


class IngApiClient:
    """API client for ING's public API."""

    def __init__(self, session: ClientSession) -> None:
        self._session = session

    async def _get_json(self, path: str) -> dict[str, Any]:
        url = BASE_URL + path
        try:
            async with self._session.get(url, timeout=20) as resp:
                if resp.status != HTTPStatus.OK:
                    txt = await resp.text()
                    raise IngApiError(
                        status=resp.status, url=str(resp.url), body_preview=txt
                    )
                return await resp.json(content_type=None)
        except (TimeoutError, ClientError) as exc:
            raise IngApiError(url=url, note="Network error") from exc

    async def fetch_exchanges(self, isin: str) -> dict[str, Any]:
        """Return available exchanges & currencies for an ISIN."""
        return await self._get_json(EXCHANGES_EP.format(isin=isin))

    async def fetch_instrument_header(
        self, isin: str, exchange_code: str | None = None
    ) -> dict[str, Any]:
        """Return instrument header (price, change, ts, currency)."""
        path = INSTRUMENT_HEADER_EP.format(isin=isin)
        if exchange_code:
            path += f"?exchangeCode={exchange_code}"
        return await self._get_json(path)
