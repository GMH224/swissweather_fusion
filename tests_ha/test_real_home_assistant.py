"""The integration running inside a real Home Assistant core."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib
import json

import pytest

from homeassistant.config_entries import (
    SOURCE_REAUTH, SOURCE_RECONFIGURE, SOURCE_USER, ConfigEntryState,
)
from homeassistant.helpers.json import JSONEncoder

from .conftest import DOMAIN, ENTRY_DATA, LATITUDE, LONGITUDE, PKG, entity

pytestmark = pytest.mark.asyncio


async def _setup(hass, entry):
    await hass.config_entries.async_add(entry)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    return entry


def _form(result, step):
    """The step is a form, and renders to JSON exactly as Home Assistant
    sends it to the browser. A form that cannot render shows the user
    "500 Internal Server Error" (v0.3.1, SWF-031-004)."""
    from homeassistant.helpers.data_entry_flow import _BaseFlowManagerView

    assert result["type"] == "form" and result["step_id"] == step, result
    rendered = _BaseFlowManagerView._prepare_result_json(None, result)
    assert json.dumps(rendered["data_schema"], cls=JSONEncoder) != "[]"


@pytest.fixture
def setups(monkeypatch):
    """Counts how often the integration is set up."""
    module = importlib.import_module(PKG)
    original, calls = module.async_setup_entry, []

    async def counting(hass, entry):
        calls.append(entry.entry_id)
        return await original(hass, entry)

    monkeypatch.setattr(module, "async_setup_entry", counting)
    return calls


async def test_setup_entities_forecast_diagnostics_unload(no_deprecations, hass, providers, new_entry):
    entry = await _setup(hass, new_entry())
    weather = hass.states.async_all("weather")
    # The hour already running has no stored forecast on a brand-new
    # installation, so the CURRENT condition starts at the next full hour;
    # the forecast itself is complete at once (checked below).
    assert len(weather) == 1 and weather[0].state != "unavailable", weather
    assert len(hass.states.async_all("sensor")) > 40

    for kind in ("hourly", "daily"):
        answer = await hass.services.async_call(
            "weather", "get_forecasts", {"entity_id": weather[0].entity_id, "type": kind},
            blocking=True, return_response=True)
        forecast = answer[weather[0].entity_id]["forecast"]
        assert forecast and forecast[0]["condition"] == "cloudy", kind

    diagnostics = importlib.import_module(f"{PKG}.diagnostics")
    report = await diagnostics.async_get_config_entry_diagnostics(hass, entry)
    text = json.dumps(report, cls=JSONEncoder)
    assert report["internal_coordinators"]["radar_reader"]["hdf5"].startswith("2.")
    for secret in ("FAKE-SRF-KEY", "FAKE-SRF-SECRET", "FAKE-MB-KEY", "FAKE-MQ-KEY", str(LATITUDE)):
        assert secret not in text, secret

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert entry.entry_id not in hass.data.get(DOMAIN, {})
    assert await hass.config_entries.async_setup(entry.entry_id)  # and loads again


async def test_radar_file_is_read_by_the_isolated_process(no_deprecations, hass, providers, new_entry):
    entry = await _setup(hass, new_entry())
    coordinator = hass.data[DOMAIN][entry.entry_id]["combiprecip_coordinator"]
    assert coordinator.last_update_success, coordinator.last_exception
    assert len(coordinator.data) == 4
    assert set(coordinator.reader_libraries) == {"h5py", "hdf5"}


async def test_alarm_announced_for_tomorrow_is_visible_today(no_deprecations, hass, providers, new_entry):
    """The reported case, 30 Dec 2026: an alarm starting the next morning
    was on the website, and the integration showed nothing."""
    wa = importlib.import_module(f"{PKG}.clients.wetteralarm")
    poi, _ = wa.find_nearest_poi(LATITUDE, LONGITUDE, wa.load_poi_index())
    start = datetime.now(timezone.utc) + timedelta(hours=20)
    providers.alarms = [{
        "id": 1, "priority": 2, "poi_ids": [poi], "de": {"title": "Sturm", "hint": "-"},
        "valid_from": start.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "valid_to": (start + timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
    }]
    await _setup(hass, new_entry())
    state = entity(hass, "official_warning")
    assert state.state == "none"  # not in force yet: automations must wait
    assert state.attributes["has_next_warning"] is True
    assert state.attributes["next_warning_title"] == "Sturm"
    assert state.attributes["next_warning_level"] == "orange"
    assert [w["title"] for w in state.attributes["upcoming_warnings"]] == ["Sturm"]
    assert entity(hass, "official_warning_active", "binary_sensor").state == "off"


@pytest.mark.parametrize("purge_days", [365, 0, 90])
async def test_first_installation_through_the_forms(no_deprecations, hass, providers, purge_days):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    _form(result, "user")
    configure = hass.config_entries.flow.async_configure
    result = await configure(result["flow_id"], {"latitude": LATITUDE, "longitude": LONGITUDE})
    _form(result, "station")
    result = await configure(result["flow_id"], {
        k: ENTRY_DATA[k] for k in ("station_temp_entity", "station_humidity_entity",
                                   "station_pressure_entity", "station_pressure_is_sea_level")})
    _form(result, "credentials")
    result = await configure(result["flow_id"], {
        "purge_days": purge_days,
        **{k: ENTRY_DATA[k] for k in ("srf_consumer_key", "srf_consumer_secret",
                                      "meteoblue_api_key", "meteonomiqs_api_key")}})
    assert result["type"] == "create_entry", result
    await hass.async_block_till_done()
    entry = result["result"]
    assert entry.state is ConfigEntryState.LOADED
    # SWF-042-007: the storage period entered here is the one in use.
    assert entry.data["purge_days"] == purge_days
    assert hass.data[DOMAIN][entry.entry_id]["retention_coordinator"]._purge_days == purge_days


async def test_nonsense_elevation_is_refused_by_the_form(hass, providers):
    providers.elevation = [float("nan")]
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"latitude": LATITUDE, "longitude": LONGITUDE})
    assert result["errors"] == {"base": "elevation_lookup_failed"}


async def test_saved_nonsense_elevation_does_not_remove_open_meteo(hass, providers, new_entry, caplog):
    entry = await _setup(hass, new_entry({"elevation_looked_up": float("nan")}))
    assert hass.data[DOMAIN][entry.entry_id]["elevation_effective"] is None
    assert "stored elevation is not usable" in caplog.text
    weather = hass.states.async_all("weather")[0].entity_id
    answer = await hass.services.async_call(
        "weather", "get_forecasts", {"entity_id": weather, "type": "hourly"},
        blocking=True, return_response=True)
    assert all(h["temperature"] is not None for h in answer[weather]["forecast"][:24])


async def test_reconfigure_reloads_exactly_once(no_deprecations, hass, providers, new_entry, setups):
    entry = await _setup(hass, new_entry())
    assert len(setups) == 1
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id})
    _form(result, "reconfigure")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"latitude": 47.0, "longitude": 7.5})
    assert result["reason"] == "reconfigure_successful", result
    await hass.async_block_till_done()
    assert entry.data["latitude"] == 47.0 and entry.unique_id == "47.0_7.5"
    assert len(setups) == 2 and entry.state is ConfigEntryState.LOADED


async def test_reauth_replaces_the_key_and_reloads_once(no_deprecations, hass, providers, new_entry, setups):
    entry = await _setup(hass, new_entry(options={"srf_consumer_key": "stale", "purge_days": 60}))
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_REAUTH, "entry_id": entry.entry_id}, data=dict(entry.data))
    _form(result, "reauth_confirm")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"srf_consumer_key": "new", "srf_consumer_secret": "new2"})
    assert result["reason"] == "reauth_successful", result
    await hass.async_block_till_done()
    assert entry.data["srf_consumer_key"] == "new"
    assert dict(entry.options) == {"purge_days": 60}
    assert len(setups) == 2 and entry.state is ConfigEntryState.LOADED


async def test_reauth_recovers_an_entry_whose_setup_failed(hass, providers, new_entry, setups, monkeypatch):
    """A rejected key can stop setup entirely. The reload after reauth
    must not depend on anything registered by a successful setup."""
    from homeassistant.exceptions import ConfigEntryAuthFailed

    counting = importlib.import_module(PKG).async_setup_entry

    async def refuse(hass, entry):
        raise ConfigEntryAuthFailed("rejected")

    monkeypatch.setattr(importlib.import_module(PKG), "async_setup_entry", refuse)
    entry = new_entry()
    await hass.config_entries.async_add(entry)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    monkeypatch.setattr(importlib.import_module(PKG), "async_setup_entry", counting)
    flow = hass.config_entries.flow.async_progress_by_handler(DOMAIN)[0]
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"srf_consumer_key": "new", "srf_consumer_secret": "new2"})
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


async def test_options_reload_once_and_only_when_changed(no_deprecations, hass, providers, new_entry, setups):
    entry = await _setup(hass, new_entry())
    options = hass.config_entries.options
    answers = {k: ENTRY_DATA[k] for k in ("station_temp_entity", "station_humidity_entity",
                                          "station_pressure_entity")}
    for purge, expected in ((45, 2), (45, 2), (60, 3)):
        result = await options.async_init(entry.entry_id)
        _form(result, "init")
        result = await options.async_configure(result["flow_id"], {**answers, "purge_days": purge})
        assert result["type"] == "create_entry", result
        await hass.async_block_till_done()
        assert entry.options["purge_days"] == purge
        assert len(setups) == expected, purge
    assert entry.state is ConfigEntryState.LOADED


async def test_failed_providers_do_not_stop_setup(hass, providers, new_entry, monkeypatch):
    from tests.http_fakes import FakeHTTPResponse

    monkeypatch.setattr(providers, "_answer", lambda url: FakeHTTPResponse(status=500))
    await _setup(hass, new_entry())
