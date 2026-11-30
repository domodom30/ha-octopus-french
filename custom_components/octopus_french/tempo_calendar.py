"""Fetch dated Tempo announcements from the public Calendrier Tempo API."""

import asyncio
import logging
from datetime import date, timedelta
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout
from homeassistant.util import dt as dt_util

from .const import TEMPO_TIME_ZONE
from .utils import tempo_tariff_day

_LOGGER = logging.getLogger(__name__)
_API_URL = "https://www.calendrier-tempo.fr/api"
_TIMEOUT = ClientTimeout(total=5)
_REFRESH_SECONDS = 55 * 60
_RETRY_SECONDS = 5 * 60
_COLOR_CODES = {"BLEU": 1, "BLANC": 2, "ROUGE": 3}


class TempoCalendar:
    """Share a bounded, date-keyed announcement cache across Octopus entries."""

    def __init__(self, session: ClientSession) -> None:
        """Initialize the client without making a network request."""
        self._session = session
        self._lock = asyncio.Lock()
        self._next_refresh = 0.0
        self._codes: dict[str, int] = {}
        self._reachable = True

    def invalidate(self) -> None:
        """Force the next call to fetch fresh announcements."""
        self._next_refresh = 0.0

    async def async_day_codes(self) -> dict[str, int]:
        """Return known codes for today and tomorrow in Paris."""
        async with self._lock:
            today = dt_util.now(TEMPO_TIME_ZONE).date()
            tomorrow = today + timedelta(days=1)
            now = asyncio.get_running_loop().time()
            if now >= self._next_refresh:
                current, upcoming = await asyncio.gather(
                    self._async_fetch_json("today"),
                    self._async_fetch_json("tomorrow"),
                )
                self._set_reachable(current is not None or upcoming is not None)
                active = tempo_tariff_day(dt_util.now(TEMPO_TIME_ZONE))
                # The source can still call the prior date "today" overnight.
                days = (
                    (active, today)
                    if active < today and self._day_code(current, active) is not None
                    else (today, tomorrow)
                )
                for day, payload in zip(days, (current, upcoming), strict=True):
                    code = self._day_code(payload, day)
                    if code is not None:
                        self._codes[day.isoformat()] = code
                if (
                    active < today
                    and not {active.isoformat(), today.isoformat()}
                    <= self._codes.keys()
                ):
                    history = await self._async_fetch_json("history?days=2")
                    rows = history.get("history") if history else None
                    if isinstance(rows, list):
                        for row in rows:
                            if not isinstance(row, dict):
                                continue
                            day, color = row.get("date"), row.get("couleur_reelle")
                            if (
                                isinstance(day, str)
                                and day in (active.isoformat(), today.isoformat())
                                and isinstance(color, str)
                                and color in _COLOR_CODES
                            ):
                                self._codes.setdefault(day, _COLOR_CODES[color])
                self._next_refresh = now + (
                    _REFRESH_SECONDS
                    if active.isoformat() in self._codes
                    else _RETRY_SECONDS
                )

            # Recheck the date in case the requests crossed midnight.
            local = dt_util.now(TEMPO_TIME_ZONE)
            today = local.date()
            valid_days = {
                tempo_tariff_day(local).isoformat(),
                today.isoformat(),
                (today + timedelta(days=1)).isoformat(),
            }
            self._codes = {
                day: code for day, code in self._codes.items() if day in valid_days
            }
            return self._codes.copy()

    def _set_reachable(self, reachable: bool) -> None:
        """Log once when the source goes down and once when it recovers."""
        if reachable == self._reachable:
            return
        self._reachable = reachable
        if reachable:
            _LOGGER.info("Calendrier Tempo is reachable again")
        else:
            _LOGGER.warning(
                "Calendrier Tempo is unreachable; red days fall back to the season"
            )

    async def _async_fetch_json(self, route: str) -> dict[str, Any] | None:
        """Read one announcement; failures never become non-red confirmations."""
        try:
            async with self._session.get(
                f"{_API_URL}/{route}", timeout=_TIMEOUT, allow_redirects=False
            ) as response:
                if response.status != 200:
                    _LOGGER.debug(
                        "Tempo calendar %s returned HTTP %s", route, response.status
                    )
                    return None
                payload: Any = await response.json()
        except (ClientError, TimeoutError, ValueError) as err:
            _LOGGER.debug("Tempo calendar %s unavailable: %s", route, err)
            return None

        return (
            payload
            if isinstance(payload, dict) and payload.get("status") == "ok"
            else None
        )

    @staticmethod
    def _day_code(payload: dict[str, Any] | None, expected_date: date) -> int | None:
        if payload is None or payload.get("date") != expected_date.isoformat():
            return None
        code = payload.get("code")
        return code if type(code) is int and code in (1, 2, 3) else None
