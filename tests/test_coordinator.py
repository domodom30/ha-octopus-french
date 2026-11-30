"""
Tests pour le scoping par PRM du coordinator électricité.

Vérifie qu'un compte avec plusieurs points de livraison (plusieurs Linky)
récupère et stocke les relevés/index de CHAQUE PRM séparément, et non plus
uniquement ceux du premier (bug de scoping mono-PRM).
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.octopus_french.coordinator import (
    OctopusFrenchDataUpdateCoordinator,
)
from custom_components.octopus_french.tempo_calendar import TempoCalendar
from custom_components.octopus_french.utils import resolve_tempo_color

_TEMPO_API = "https://www.calendrier-tempo.fr/api"


def _make_coordinator(
    account_data: dict[str, Any],
) -> OctopusFrenchDataUpdateCoordinator:
    """Instancie le coordinator sans passer par l'init lourd de DataUpdateCoordinator."""
    coordinator = OctopusFrenchDataUpdateCoordinator.__new__(
        OctopusFrenchDataUpdateCoordinator
    )
    coordinator.account_number = "ACC-123"

    api_client = AsyncMock()
    api_client.get_account_data.return_value = account_data

    async def _readings(
        account_id: str,
        start: str,
        end: str,
        prm_id: str,
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        return [{"startAt": "2026-05-01T00:00:00", "prm": prm_id, "value": prm_id}]

    async def _index(account_number: str, prm_id: str) -> dict[str, Any]:
        return {"prm": prm_id, "tariff_type": "BASE"}

    api_client.get_energy_readings.side_effect = _readings
    api_client.get_electricity_index.side_effect = _index
    api_client.get_all_payment_requests.return_value = {}
    coordinator.api_client = api_client
    return coordinator


async def test_electricity_scoped_per_prm() -> None:
    """Chaque PRM doit obtenir ses propres relevés et index."""
    account_data = {
        "account_id": "ID-1",
        "account_number": "ACC-123",
        "supply_points": {
            "electricity": [
                {"prm": "PRM_A", "distributorStatus": "SERVC"},
                {"prm": "PRM_B", "distributorStatus": "SERVC"},
            ],
            "gas": [],
        },
        "agreements": [],
        "ledgers": {},
    }

    coordinator = _make_coordinator(account_data)
    result = await coordinator._fetch_all_data()

    by_prm = result["electricity_by_prm"]
    assert set(by_prm) == {"PRM_A", "PRM_B"}
    # Chaque PRM porte SES propres données, pas celles du premier.
    assert by_prm["PRM_A"]["readings"][0]["prm"] == "PRM_A"
    assert by_prm["PRM_B"]["readings"][0]["prm"] == "PRM_B"
    assert by_prm["PRM_A"]["index"]["prm"] == "PRM_A"
    assert by_prm["PRM_B"]["index"]["prm"] == "PRM_B"


@pytest.mark.parametrize(
    ("code", "expected_color", "expected_detectable"),
    [
        pytest.param(1, "HIVER", True, id="bleu"),
        pytest.param(2, "HIVER", True, id="blanc"),
        pytest.param(3, "ROUGE", True, id="rouge"),
        pytest.param(0, "HIVER", False, id="zero"),
        pytest.param(True, "HIVER", False, id="bool"),
        pytest.param("3", "HIVER", False, id="str"),
        pytest.param(3.0, "HIVER", False, id="float"),
    ],
)
async def test_tempo_calendar_validates_payload_and_keeps_octopus_data(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
    code: object,
    expected_color: str,
    expected_detectable: bool,
) -> None:
    """Only a valid announcement for the exact Paris date is used."""
    freezer.move_to("2026-11-26T08:30:00Z")
    aioclient_mock.get(
        "https://www.calendrier-tempo.fr/api/today",
        json={"status": "ok", "date": "2026-11-26", "code": code},
    )
    aioclient_mock.get(
        "https://www.calendrier-tempo.fr/api/tomorrow",
        json={"status": "ok", "date": "2026-11-26", "code": 3},
    )
    coordinator = _make_coordinator(
        {
            "account_id": "ID-1",
            "account_number": "ACC-123",
            "supply_points": {
                "electricity": [
                    {"prm": "PRM_A", "provider_temporal_classes": [{"code": "HPP"}]},
                    {"prm": "PRM_B"},
                ]
            },
        }
    )
    coordinator.hass = hass
    data = await coordinator._async_update_data()
    assert data["electricity_by_prm"]["PRM_A"]["readings"]
    today = resolve_tempo_color(data, "PRM_A")
    assert today["color"] == expected_color
    assert today["red_day_detectable"] is expected_detectable
    assert resolve_tempo_color(data, "PRM_A", 1)["red_day_detectable"] is False
    assert resolve_tempo_color(data, "PRM_B")["color"] is None
    await coordinator._async_update_data()
    assert len(aioclient_mock.mock_calls) == 2


async def test_tempo_calendar_outage_does_not_roll_red_forward(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Reuse an announced day after midnight but never apply it to a different date."""
    freezer.move_to("2026-11-25T20:00:00Z")
    today_url = "https://www.calendrier-tempo.fr/api/today"
    tomorrow_url = "https://www.calendrier-tempo.fr/api/tomorrow"
    aioclient_mock.get(
        today_url, json={"status": "ok", "date": "2026-11-25", "code": 2}
    )
    aioclient_mock.get(
        tomorrow_url, json={"status": "ok", "date": "2026-11-26", "code": 3}
    )
    coordinator = _make_coordinator(
        {
            "account_id": "ID-1",
            "account_number": "ACC-123",
            "supply_points": {
                "electricity": [
                    {"prm": "PRM_A", "provider_temporal_classes": [{"code": "HPP"}]}
                ]
            },
        }
    )
    coordinator.hass = hass
    data = await coordinator._async_update_data()
    assert resolve_tempo_color(data, "PRM_A", 1)["color"] == "ROUGE"

    freezer.move_to("2026-11-26T00:00:00Z")
    aioclient_mock.clear_requests()
    aioclient_mock.get(today_url, status=503)
    aioclient_mock.get(tomorrow_url, json={"status": "unavailable", "code": 0})
    data = await coordinator._async_update_data()
    assert resolve_tempo_color(data, "PRM_A")["color"] == "HIVER"
    assert resolve_tempo_color(data, "PRM_A", 1)["color"] == "ROUGE"

    freezer.move_to("2026-11-26T06:00:00Z")
    data = await coordinator._async_update_data()
    assert resolve_tempo_color(data, "PRM_A")["color"] == "ROUGE"
    assert resolve_tempo_color(data, "PRM_A", 1)["red_day_detectable"] is False

    freezer.move_to("2026-11-27T06:00:00Z")
    data = await coordinator._async_update_data()
    assert resolve_tempo_color(data, "PRM_A")["color"] == "HIVER"
    assert resolve_tempo_color(data, "PRM_A")["red_day_detectable"] is False


async def test_tempo_calendar_cold_start_before_7(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Recover the active date from official history after an overnight restart."""
    freezer.move_to("2026-11-27T04:00:00Z")
    url = "https://www.calendrier-tempo.fr/api"
    aioclient_mock.get(
        f"{url}/today", json={"status": "ok", "date": "2026-11-27", "code": 2}
    )
    aioclient_mock.get(f"{url}/tomorrow", json={"status": "unavailable", "code": 0})
    aioclient_mock.get(
        f"{url}/history?days=2",
        json={
            "status": "ok",
            "history": [
                {"date": "2026-11-25", "couleur_reelle": "ROUGE"},
                {"date": "2026-11-26", "couleur_reelle": "ROUGE"},
                {"date": "2026-11-27", "couleur_reelle": "ROUGE"},
            ],
        },
    )
    calendar = TempoCalendar(async_get_clientsession(hass))
    assert await calendar.async_day_codes() == {"2026-11-26": 3, "2026-11-27": 2}


async def test_tempo_calendar_retries_sooner_after_outage(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An outage is logged once and retried after 5 minutes, not after an hour."""
    freezer.move_to("2026-11-26T10:00:00Z")
    aioclient_mock.get(f"{_TEMPO_API}/today", status=503)
    aioclient_mock.get(f"{_TEMPO_API}/tomorrow", status=503)
    calendar = TempoCalendar(async_get_clientsession(hass))

    assert await calendar.async_day_codes() == {}
    freezer.tick(4 * 60)
    assert await calendar.async_day_codes() == {}
    assert len(aioclient_mock.mock_calls) == 2

    freezer.tick(2 * 60)
    assert await calendar.async_day_codes() == {}
    assert len(aioclient_mock.mock_calls) == 4
    assert caplog.text.count("Calendrier Tempo is unreachable") == 1

    aioclient_mock.clear_requests()
    aioclient_mock.get(
        f"{_TEMPO_API}/today", json={"status": "ok", "date": "2026-11-26", "code": 3}
    )
    aioclient_mock.get(f"{_TEMPO_API}/tomorrow", json={"status": "unavailable"})
    freezer.tick(6 * 60)
    assert await calendar.async_day_codes() == {"2026-11-26": 3}
    assert "Calendrier Tempo is reachable again" in caplog.text


async def test_tempo_calendar_retries_sooner_when_today_is_missing(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A reachable source without today's code is retried after 5 minutes."""
    freezer.move_to("2026-11-26T10:00:00Z")
    aioclient_mock.get(f"{_TEMPO_API}/today", status=503)
    aioclient_mock.get(
        f"{_TEMPO_API}/tomorrow", json={"status": "ok", "date": "2026-11-27", "code": 2}
    )
    calendar = TempoCalendar(async_get_clientsession(hass))

    assert await calendar.async_day_codes() == {"2026-11-27": 2}
    freezer.tick(6 * 60)
    await calendar.async_day_codes()
    assert len(aioclient_mock.mock_calls) == 4


async def test_tempo_calendar_cache_is_shorter_than_coordinator_interval(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """An hourly coordinator poll always refreshes, and invalidate() forces it."""
    freezer.move_to("2026-11-26T10:00:00Z")
    aioclient_mock.get(
        f"{_TEMPO_API}/today", json={"status": "ok", "date": "2026-11-26", "code": 2}
    )
    aioclient_mock.get(f"{_TEMPO_API}/tomorrow", json={"status": "unavailable"})
    calendar = TempoCalendar(async_get_clientsession(hass))

    await calendar.async_day_codes()
    freezer.tick(30 * 60)
    await calendar.async_day_codes()
    assert len(aioclient_mock.mock_calls) == 2

    calendar.invalidate()
    await calendar.async_day_codes()
    assert len(aioclient_mock.mock_calls) == 4

    freezer.tick(59 * 60)
    await calendar.async_day_codes()
    assert len(aioclient_mock.mock_calls) == 6


@pytest.mark.parametrize(
    ("today", "expected_start"),
    [
        pytest.param("2026-09-03T12:00:00", date(2026, 8, 1), id="early_month"),
        pytest.param("2026-09-20T12:00:00", date(2026, 8, 25), id="mid_month"),
    ],
)
async def test_electricity_window_covers_previous_month_at_rollover(
    freezer: FrozenDateTimeFactory, today: str, expected_start: date
) -> None:
    """
    Début de mois : le mois précédent est demandé en entier (issue #87).

    Les capteurs mensuels l'affichent encore tant que le premier relevé du
    nouveau mois n'est pas arrivé ; ensuite, seul le recouvrement d'une
    semaine reste nécessaire à l'import des statistiques.
    """
    freezer.move_to(today)
    account_data = {
        "account_id": "ID-1",
        "account_number": "ACC-123",
        "supply_points": {
            "electricity": [{"prm": "PRM_A", "distributorStatus": "SERVC"}],
            "gas": [],
        },
        "agreements": [],
        "ledgers": {},
    }
    coordinator = _make_coordinator(account_data)

    await coordinator._fetch_all_data()

    start = coordinator.api_client.get_energy_readings.call_args.args[1]
    assert datetime.fromisoformat(start).date() == expected_start


async def test_electricity_readings_use_own_property_id() -> None:
    """Chaque PRM interroge SA property, pas celle du premier logement (issue #56).

    Deux compteurs sur deux logements (properties) distincts : les relevés du
    second ne doivent pas être demandés sur la property du premier.
    """
    account_data = {
        "account_id": "PROP-1",
        "account_number": "ACC-123",
        "supply_points": {
            "electricity": [
                {
                    "prm": "PRM_A",
                    "distributorStatus": "SERVC",
                    "property_id": "PROP-1",
                },
                {
                    "prm": "PRM_B",
                    "distributorStatus": "SERVC",
                    "property_id": "PROP-2",
                },
            ],
            "gas": [],
        },
        "agreements": [],
        "ledgers": {},
    }

    coordinator = _make_coordinator(account_data)

    property_by_prm: dict[str, str] = {}

    async def _readings(
        property_id: str,
        start: str,
        end: str,
        prm_id: str,
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        property_by_prm[prm_id] = property_id
        return [{"prm": prm_id}]

    coordinator.api_client.get_energy_readings.side_effect = _readings

    await coordinator._fetch_all_data()

    assert property_by_prm == {"PRM_A": "PROP-1", "PRM_B": "PROP-2"}


async def test_electricity_property_id_falls_back_to_account_id() -> None:
    """Sans property_id sur le compteur, on retombe sur account_id (compat)."""
    account_data = {
        "account_id": "PROP-1",
        "account_number": "ACC-123",
        "supply_points": {
            "electricity": [
                {"prm": "PRM_A", "distributorStatus": "SERVC"},
            ],
            "gas": [],
        },
        "agreements": [],
        "ledgers": {},
    }

    coordinator = _make_coordinator(account_data)

    seen: dict[str, str] = {}

    async def _readings(
        property_id: str,
        start: str,
        end: str,
        prm_id: str,
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        seen[prm_id] = property_id
        return []

    coordinator.api_client.get_energy_readings.side_effect = _readings

    await coordinator._fetch_all_data()

    assert seen == {"PRM_A": "PROP-1"}


async def test_resiliated_supply_point_is_filtered_out() -> None:
    """Un point de livraison résilié (RESIL) est exclu du fetch."""
    account_data = {
        "account_id": "ID-1",
        "account_number": "ACC-123",
        "supply_points": {
            "electricity": [
                {"prm": "PRM_A", "distributorStatus": "SERVC"},
                {"prm": "PRM_OLD", "distributorStatus": "RESIL"},
            ],
            "gas": [],
        },
        "agreements": [],
        "ledgers": {},
    }

    coordinator = _make_coordinator(account_data)
    result = await coordinator._fetch_all_data()

    assert set(result["electricity_by_prm"]) == {"PRM_A"}


async def test_resiliated_but_powered_supply_point_is_kept() -> None:
    """Un RESIL distributeur encore alimenté reste exposé (issue #75).

    `distributorStatus` suit le contrat d'accès Enedis, pas la fourniture : il
    reste à RESIL après un changement de fournisseur alors que le compteur est
    alimenté et sous contrat.
    """
    account_data = {
        "account_id": "ID-1",
        "account_number": "ACC-123",
        "supply_points": {
            "electricity": [
                {
                    "prm": "PRM_ALIM",
                    "distributorStatus": "RESIL",
                    "poweredStatus": "ALIM",
                },
                {
                    "prm": "PRM_LIMI",
                    "distributorStatus": "RESIL",
                    "poweredStatus": "LIMI",
                },
            ],
            "gas": [],
        },
        "agreements": [],
        "ledgers": {},
    }

    coordinator = _make_coordinator(account_data)
    result = await coordinator._fetch_all_data()

    assert set(result["electricity_by_prm"]) == {"PRM_ALIM"}
