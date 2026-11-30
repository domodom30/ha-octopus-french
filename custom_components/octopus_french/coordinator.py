"""Data update coordinator for Octopus French Energy."""

import asyncio
import logging
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from .const import DEFAULT_SCAN_INTERVAL, PREVIOUS_MONTH_OVERLAP_DAYS
from .octopus_french import OctopusAuthError, OctopusConnectionError
from .repairs import async_update_issues
from .tempo_calendar import TempoCalendar
from .utils import is_electricity_meter_active, is_tempo_contract

if TYPE_CHECKING:
    from .octopus_french import OctopusFrenchApiClient
    from .statistics_import import OctopusStatisticsImporter

_LOGGER = logging.getLogger(__name__)
_TEMPO_CALENDAR: HassKey[TempoCalendar] = HassKey("octopus_french_tempo_calendar")


class OctopusFrenchDataUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching data from the API."""

    def __init__(
        self,
        hass: HomeAssistant,
        api_client: OctopusFrenchApiClient,
        account_number: str,
        config_entry: ConfigEntry,
    ) -> None:
        """Initialize coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name="Octopus French Energy",
            update_interval=timedelta(minutes=DEFAULT_SCAN_INTERVAL),
            config_entry=config_entry,
        )
        self.api_client = api_client
        self.account_number = account_number
        self.statistics_importer: OctopusStatisticsImporter | None = None

    async def _async_setup(self) -> None:
        """Refetch Tempo announcements when the entry is (re)loaded."""
        if calendar := self.hass.data.get(_TEMPO_CALENDAR):
            calendar.invalidate()

    async def _async_update_data(self) -> dict[str, Any]:
        """Fetch data from API."""
        try:
            data = await self._fetch_all_data()
        except OctopusAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except OctopusConnectionError as err:
            raise UpdateFailed(f"Connection error: {err}") from err
        except UpdateFailed:
            raise
        except Exception as err:
            raise UpdateFailed(f"Error communicating with API: {err}") from err

        if any(is_tempo_contract(data, prm) for prm in data["electricity_by_prm"]):
            calendar = self.hass.data.get(_TEMPO_CALENDAR)
            if calendar is None:
                calendar = self.hass.data[_TEMPO_CALENDAR] = TempoCalendar(
                    async_get_clientsession(self.hass)
                )
            data["tempo_day_codes"] = await calendar.async_day_codes()

        async_update_issues(self.hass, data)
        return data

    async def _fetch_all_data(self) -> dict[str, Any]:
        """Fetch all data from API."""
        account_data = await self.api_client.get_account_data(self.account_number)
        account_id = account_data.get("account_id")
        account_number = account_data.get("account_number")

        if not account_id:
            raise UpdateFailed("Missing account_id in API response")
        if not account_number:
            raise UpdateFailed("Missing account_number in API response")

        supply_points = account_data.setdefault("supply_points", {})
        supply_points["electricity"] = [
            sp
            for sp in supply_points.get("electricity", [])
            if is_electricity_meter_active(sp)
        ]

        electricity_supply_points = supply_points["electricity"]
        electricity_meter_ids = [
            sp.get("prm") for sp in electricity_supply_points if sp.get("prm")
        ]
        property_id_by_prm = {
            sp["prm"]: sp.get("property_id") or account_id
            for sp in electricity_supply_points
            if sp.get("prm")
        }
        gas_supply_points = [sp for sp in supply_points.get("gas", []) if sp.get("prm")]

        now = dt_util.now()
        today_midnight = dt_util.start_of_local_day(now)
        overlap_start = today_midnight - timedelta(days=PREVIOUS_MONTH_OVERLAP_DAYS)
        electricity_start = min(
            today_midnight.replace(day=1) - timedelta(days=PREVIOUS_MONTH_OVERLAP_DAYS),
            overlap_start.replace(day=1),
        ).isoformat()
        date_end = now.isoformat()
        gas_start = (today_midnight - timedelta(days=365)).isoformat()

        async def fetch_electricity_for_prm(prm_id: str) -> tuple[str, list, Any]:
            try:
                readings = await self.api_client.get_energy_readings(
                    property_id_by_prm.get(prm_id, account_id),
                    electricity_start,
                    date_end,
                    prm_id,
                    utility_type="electricity",
                    reading_frequency="DAY_INTERVAL",
                    reading_quality="ACTUAL",
                    first=100,
                )
                index = await self.api_client.get_electricity_index(
                    account_number, prm_id
                )
            except OctopusConnectionError as err:
                _LOGGER.warning(
                    "Failed to fetch electricity data for PRM %s: %s", prm_id, err
                )
                return prm_id, [], None
            else:
                return prm_id, readings, index

        async def fetch_gas_for_pce(meter: dict[str, Any]) -> tuple[str, dict]:
            """Fetch a PCE's readings, trying sources in order of preference."""
            pce_ref = meter["prm"]
            property_id = meter.get("property_id") or account_id
            gas_data: dict[str, Any] = {
                "monthly": [],
                "daily": [],
                "index": [],
                "source": None,
            }

            try:
                gas_data["monthly"] = await self.api_client.get_energy_readings(
                    property_id,
                    gas_start,
                    date_end,
                    pce_ref,
                    utility_type="gas",
                    reading_frequency="MONTH_INTERVAL",
                    first=100,
                )
                if gas_data["monthly"]:
                    gas_data["source"] = "measurements"
                    gas_data["daily"] = await self.api_client.get_energy_readings(
                        property_id,
                        gas_start,
                        date_end,
                        pce_ref,
                        utility_type="gas",
                        reading_frequency="DAY_INTERVAL",
                        first=100,
                    )
                else:
                    gas_data["index"] = await self.api_client.get_gas_readings(
                        account_number, pce_ref, gas_start, date_end
                    )
                    if gas_data["index"]:
                        gas_data["source"] = "gasReading"
            except OctopusConnectionError as err:
                _LOGGER.warning("Failed to fetch gas data for PCE %s: %s", pce_ref, err)
                return pce_ref, gas_data

            if gas_data["source"] is None:
                _LOGGER.warning(
                    "No gas reading returned for PCE %s between %s and %s: "
                    "consumption and cost will stay at 0",
                    pce_ref,
                    gas_start,
                    date_end,
                )
            else:
                _LOGGER.debug(
                    "Gas readings for PCE %s from %s (%s monthly, %s daily, %s index)",
                    pce_ref,
                    gas_data["source"],
                    len(gas_data["monthly"]),
                    len(gas_data["daily"]),
                    len(gas_data["index"]),
                )

            return pce_ref, gas_data

        ledgers = account_data.get("ledgers", {})

        async def fetch_payments() -> dict:
            try:
                return await self.api_client.get_all_payment_requests(ledgers)
            except OctopusConnectionError as err:
                _LOGGER.warning("Failed to fetch payment requests: %s", err)
                return {}

        electricity_results, gas_results, payment_requests = await asyncio.gather(
            asyncio.gather(
                *(fetch_electricity_for_prm(prm) for prm in electricity_meter_ids)
            ),
            asyncio.gather(*(fetch_gas_for_pce(sp) for sp in gas_supply_points)),
            fetch_payments(),
        )

        account_data["electricity_by_prm"] = {
            prm_id: {"readings": readings, "index": index}
            for prm_id, readings, index in electricity_results
        }
        gas_by_pce = dict(gas_results)
        account_data["gas_by_pce"] = gas_by_pce
        account_data["gas"] = [
            reading
            for gas_data in gas_by_pce.values()
            for reading in gas_data["monthly"]
        ]
        account_data["payment_requests"] = payment_requests

        _LOGGER.debug(
            "Account data updated successfully for account %s", account_number
        )
        return account_data
