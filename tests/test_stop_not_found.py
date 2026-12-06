"""HTTP 404 pro jedno nástupiště nesmí shodit ostatní (zrušené/přečíslované `stop_id`)."""

from __future__ import annotations

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMockResponse

from homeassistant.config_entries import ConfigEntryState, ConfigSubentryData
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir

from custom_components.pid_departure_boards.const import DOMAIN

from .conftest import API
from .test_init import NOW, STOP_ID, setup

MISSING_ID = "U9999Z999P"


def _subentry(stop_id: str, name: str, platform: str) -> ConfigSubentryData:
    return ConfigSubentryData(
        data={
            "stop_id": stop_id,
            "stop_name": name,
            "platform": platform,
            "routes": [],
            "limit": 5,
        },
        subentry_type="stop",
        title=f"{name} {platform}",
        unique_id=stop_id,
    )


def make_two_stop_entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="PID Departure Boards",
        data={"api_key": "secret"},
        unique_id="abc",
        subentries_data=[
            _subentry(STOP_ID, "Anděl", "B"),
            _subentry(MISSING_ID, "Mokrá", "D"),
        ],
    )


def _issue_id(entry: MockConfigEntry) -> str:
    subentry = next(s for s in entry.subentries.values() if s.unique_id == MISSING_ID)
    return f"stop_not_found_{subentry.subentry_id}"


@pytest.fixture
def board_api(aioclient_mock, departureboards, stops_payload):
    """Odjezdy pro `STOP_ID`, pro `MISSING_ID` podle `state["status"]` (výchozí 404)."""
    state = {"status": 404}

    async def handler(method, url, data):
        if MISSING_ID in str(url):
            if state["status"] == 200:
                return AiohttpClientMockResponse(method, url, json=departureboards)
            return AiohttpClientMockResponse(method, url, status=state["status"])
        return AiohttpClientMockResponse(method, url, json=departureboards)

    aioclient_mock.get(f"{API}/v2/gtfs/stops", json=stops_payload)
    aioclient_mock.get(f"{API}/v2/pid/departureboards", side_effect=handler)
    state["mock"] = aioclient_mock
    return state


async def test_missing_stop_does_not_break_other_stops(
    hass: HomeAssistant, board_api, freezer
) -> None:
    freezer.move_to(NOW)
    entry = make_two_stop_entry()
    await setup(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("sensor.andel_b").state == "2026-10-05T10:02:00+00:00"
    assert hass.states.get("sensor.mokra_d").state == "unavailable"


async def test_missing_stop_creates_repair_issue(
    hass: HomeAssistant, board_api, freezer
) -> None:
    freezer.move_to(NOW)
    entry = make_two_stop_entry()
    await setup(hass, entry)

    issue = ir.async_get(hass).async_get_issue(DOMAIN, _issue_id(entry))
    assert issue is not None
    assert issue.translation_key == "stop_not_found"
    assert issue.translation_placeholders == {"name": "Mokrá D", "stop_id": MISSING_ID}
    assert issue.severity is ir.IssueSeverity.ERROR
    # dostupné nástupiště issue nemá
    assert len(ir.async_get(hass).issues) == 1


async def test_missing_stop_recovers_and_clears_issue(
    hass: HomeAssistant, board_api, freezer
) -> None:
    freezer.move_to(NOW)
    entry = make_two_stop_entry()
    await setup(hass, entry)
    assert ir.async_get(hass).async_get_issue(DOMAIN, _issue_id(entry)) is not None

    board_api["status"] = 200  # PID nástupiště zase vrací data
    await hass.services.async_call(
        DOMAIN, "refresh", {"entity_id": ["sensor.mokra_d"]}, blocking=True
    )
    await hass.async_block_till_done()

    assert hass.states.get("sensor.mokra_d").state == "2026-10-05T10:02:00+00:00"
    assert ir.async_get(hass).async_get_issue(DOMAIN, _issue_id(entry)) is None


async def test_server_error_on_one_stop_still_retries_setup(
    hass: HomeAssistant, board_api, freezer
) -> None:
    """Jen 404 je izolované; jiné chyby (zde 500) dál znamenají retry celého setupu."""
    freezer.move_to(NOW)
    board_api["status"] = 500
    entry = make_two_stop_entry()
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert ir.async_get(hass).async_get_issue(DOMAIN, _issue_id(entry)) is None


@pytest.mark.parametrize("service", ["get_route_shapes", "get_vehicle_positions"])
async def test_route_services_reject_unavailable_stop(
    hass: HomeAssistant, board_api, freezer, service: str
) -> None:
    freezer.move_to(NOW)
    await setup(hass, make_two_stop_entry())

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            service,
            {"entity_id": "sensor.mokra_d"},
            blocking=True,
            return_response=True,
        )
