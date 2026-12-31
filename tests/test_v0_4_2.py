"""v0.4.2: alarms announced more than 6 hours ahead, small hardening, and the
Home Assistant 2026.12.3 baseline. The behaviour inside a real Home Assistant
is tested in tests_ha/."""
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from swissweather_fusion import coordinator as coord
from swissweather_fusion import provider_validation as pv
from swissweather_fusion import sensor as sensor_mod
from swissweather_fusion.clients import combiprecip as cp
from swissweather_fusion.clients import open_meteo as om
from swissweather_fusion.clients import srf
from swissweather_fusion.clients import wetteralarm as wa
from swissweather_fusion.const import WETTERALARM_LOOKAHEAD

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "custom_components" / "swissweather_fusion"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "radar_security"
NOW = datetime(2026, 12, 30, 20, 0, tzinfo=timezone.utc)


def _alarm(i, start_h, *, hours=12, priority=1, title="Sturm", start=None):
    begin = NOW + timedelta(hours=start_h)
    iso = lambda t: t.strftime("%Y-%m-%dT%H:%M:%S.000Z")  # noqa: E731
    return {"id": i, "priority": priority, "poi_ids": [7], "de": {"title": title},
            "valid_from": start or iso(begin), "valid_to": iso(begin + timedelta(hours=hours))}


def _attrs(alarms):
    payload = {"meteo_alarms": alarms}
    active = wa.parse_all_alarms(payload, 7, now=NOW)
    entity = object.__new__(sensor_mod.OfficialWarningSensor)
    entity._runtime = {"wetteralarm_coordinator": SimpleNamespace(
        warning=active[0] if active else wa.WeatherWarning(), warnings=active,
        upcoming_warnings=wa.parse_all_alarms(payload, 7, now=NOW, lookahead=WETTERALARM_LOOKAHEAD),
        poi_id=7, poi_distance_km=0.1)}
    return entity.native_value, entity.extra_state_attributes


# --- SWF-042-001 ------------------------------------------------------------
@pytest.mark.parametrize("hours", [1, 6.1, 12, 24, 72, 240])
def test_an_announced_alarm_is_visible_however_far_ahead(hours):
    """30 Dec 2026, live: start at 09:00 the next morning, nothing shown."""
    state, attrs = _attrs([_alarm(1, hours)])
    assert state == "none"
    assert attrs["has_next_warning"] is True and attrs["next_warning_title"] == "Sturm"


def test_several_announced_alarms_are_all_listed_soonest_first():
    state, attrs = _attrs([
        _alarm(1, 40, priority=3, title="Schnee"), _alarm(2, 13, title="Frost"),
        _alarm(3, 13, priority=2, title="Sturm"), _alarm(4, -1, title="Regen")])
    assert state == "yellow" and attrs["title"] == "Regen"
    assert [w["title"] for w in attrs["upcoming_warnings"]] == ["Sturm", "Frost", "Schnee"]
    assert attrs["next_warning_title"] == "Sturm" and attrs["upcoming_warning_count"] == 3


def test_expired_and_foreign_alarms_stay_hidden():
    other = {**_alarm(2, 5), "poi_ids": [8]}
    _, attrs = _attrs([_alarm(1, -20), other])
    assert attrs["has_next_warning"] is False and "upcoming_warnings" not in attrs


@pytest.mark.parametrize("start", ["0001-01-01T00:00:00.000Z", "9999-12-31T23:59:59.000Z"])
def test_nonsense_dates_do_not_fail_the_poll(start):
    alarm = {**_alarm(1, 5), "valid_from": start}
    wa.parse_all_alarms({"meteo_alarms": [alarm]}, 7, now=NOW, lookahead=WETTERALARM_LOOKAHEAD)


def test_warning_attributes_stay_below_the_recorder_limit():
    _, attrs = _attrs([_alarm(i, 10 + i, title="x" * 200) for i in range(100)])
    assert len(attrs["upcoming_warnings"]) == 10 and attrs["upcoming_warning_count"] == 100
    assert len(json.dumps(attrs, default=str)) < 16384


# --- SWF-042-002 ------------------------------------------------------------
BAD = [float("nan"), float("inf"), float("-inf"), 1e9, -501, "abc", None, True, [], {}]


@pytest.mark.parametrize("value", BAD)
def test_unusable_elevations_become_unknown(value):
    assert pv.valid_elevation_m(value) is None
    assert om.parse_elevation_response({"elevation": [value]}) is None
    assert om.parse_forecast_response({"hourly": {"time": []}, "elevation": value}).grid_elevation_m is None


@pytest.mark.parametrize("value", [0, 0.0, -430.0, 471, "540.5", 4634.0, 9000.0])
def test_real_elevations_pass(value):
    assert pv.valid_elevation_m(value) == float(value)
    assert om.parse_elevation_response({"elevation": [value]}) == float(value)


@pytest.mark.parametrize("payload", [{"elevation": 540.0}, {"elevation": {"a": 1}}, {}])
def test_elevation_lookup_with_the_wrong_shape_is_unknown(payload):
    assert om.parse_elevation_response(payload) is None


# --- SWF-042-003 ------------------------------------------------------------
@pytest.mark.parametrize("payload", [
    {"access_token": float("inf")}, {"access_token": 123}, {"access_token": ["a"]},
    {"access_token": "  "}, {"access_token": None}, {}, [], None])
def test_srf_token_must_be_text(payload):
    with pytest.raises(ValueError, match="No access_token"):
        srf.parse_token_response(payload)


def test_srf_token_error_names_fields_but_no_values():
    with pytest.raises(ValueError) as info:
        srf.parse_token_response({"access_token": 99887766, "client_secret": "S3cr3t"})
    assert "client_secret" in str(info.value)
    assert "S3cr3t" not in str(info.value) and "99887766" not in str(info.value)


# --- SWF-042-004 ------------------------------------------------------------
def test_reader_reports_the_libraries_it_used():
    client = cp.CombiPrecipClient.__new__(cp.CombiPrecipClient)
    client._points, client._last_asset_quality, client.reader_libraries = [], 9, None
    client.extract_from_bytes((FIXTURES / "valid_small.h5").read_bytes())
    import h5py
    assert client.reader_libraries == {"h5py": h5py.__version__, "hdf5": h5py.version.hdf5_version}


@pytest.mark.parametrize("version,level", [("1.14.6", logging.WARNING), ("2.0.0", logging.INFO)])
def test_library_versions_are_logged_once_and_old_ones_as_warning(caplog, version, level):
    caplog.set_level(logging.INFO)
    c = object.__new__(coord.CombiPrecipCoordinator)
    c._libraries_logged = False
    c._client = SimpleNamespace(reader_libraries={"h5py": "3.16.0", "hdf5": version})
    c._log_reader_libraries_once()
    c._log_reader_libraries_once()
    records = [r for r in caplog.records if "HDF5" in r.getMessage()]
    assert [r.levelno for r in records] == [level] and version in records[0].getMessage()


# --- SWF-042-005 / 006 ------------------------------------------------------
def test_baseline_and_version():
    assert json.loads((ROOT / "hacs.json").read_text())["homeassistant"] == "2026.12.3"
    assert json.loads((PKG / "manifest.json").read_text())["version"] == "0.4.2"


def test_no_api_home_assistant_has_announced_to_remove():
    """Names checked against the Home Assistant 2026.12.3 source and
    developer blog on 30 Dec 2026."""
    banned = [
        r"add_update_listener", r"data_entry_flow import .*\bFlowResult\b", r"[^g]FlowResult\b",
        r"OptionsFlowWithConfigEntry", r"hass\.data(\.get\(|\[)[\"']integrations",
        r"get_astral_location\b", r"get_location_astral_event_next", r"CONN_CLASS_",
        r"\bvia_device\b", r"import voluptuous", r"default_(name|model|manufacturer)\s*=", r"async_get_device\(",
        r"async_add_job", r"async_run_job", r"async_add_hass_job", r"_set_confirm_only",
        r"\bATTR_WEATHER_", r"SERVICE_GET_FORECASTS", r"SERVICE_PRESS", r"\bCONCENTRATION_",
        r"asyncio\.iscoroutinefunction", r"get_event_loop", r"utcfromtimestamp", r"datetime\.utcnow",
        r"self\.entity_id\s*=",
    ]
    for path in PKG.rglob("*.py"):
        code = re.sub(r'""".*?"""', "", path.read_text(), flags=re.S)
        code = "\n".join(line.split("#")[0] for line in code.splitlines())
        for pattern in banned:
            assert not re.search(pattern, code), f"{path.name}: {pattern}"
