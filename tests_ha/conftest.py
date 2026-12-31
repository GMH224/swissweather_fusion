"""Tests inside a real Home Assistant core (v0.4.2, SWF-042-006).

tests/ checks the logic against small stand-ins for Home Assistant. These
tests start the real core instead: config flow, setup, entities, services,
diagnostics, reload and unload, as on a live system. Only the weather
providers are fake (see FakeProviders); the radar file goes through the
real isolated reader process.

They need the supported baseline (Python 3.14.2+, homeassistant==2026.12.3)
and are run separately from tests/, whose stand-ins would hide the real
package:

    pip install homeassistant==2026.12.3 -r requirements-test-ha.txt
    python -m pytest tests_ha
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib
import json
import logging
import os
from pathlib import Path
import re
import sys

import h5py
import numpy as np
import pytest
import pytest_asyncio

from homeassistant import block_async_io, bootstrap
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.runner import RuntimeConfig

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tests.http_fakes import FakeHTTPResponse  # noqa: E402

DOMAIN = "swissweather_fusion"
PKG = f"custom_components.{DOMAIN}"
LATITUDE, LONGITUDE = 46.9481, 7.4474

ENTRY_DATA = {
    "latitude": LATITUDE, "longitude": LONGITUDE,
    "elevation_override": None, "elevation_looked_up": 540.0,
    "station_temp_entity": "sensor.t", "station_humidity_entity": "sensor.h",
    "station_pressure_entity": "sensor.p", "station_pressure_is_sea_level": True,
    "srf_consumer_key": "FAKE-SRF-KEY", "srf_consumer_secret": "FAKE-SRF-SECRET",
    "meteoblue_api_key": "FAKE-MB-KEY", "meteonomiqs_api_key": "FAKE-MQ-KEY",
    "open_meteo_api_key": None, "purge_days": 90,
}


def _radar_file(path: Path, when: datetime) -> bytes:
    raster = np.full((640, 710), np.inf)
    raster[300:340, 300:400] = 1.5
    with h5py.File(path, "w") as f:
        f.create_dataset("dataset1/data1/data", data=raster, chunks=(640, 710), compression="gzip")
        f.create_group("dataset1/data1/what").attrs.update(
            {"gain": 1.0, "offset": 0.0, "nodata": np.nan, "undetect": np.inf})
        f.create_group("what").attrs.update({
            "date": np.bytes_(when.strftime("%Y%m%d").encode()),
            "time": np.bytes_(when.strftime("%H%M%S").encode())})
        f.create_group("where").attrs.update({
            "LL_lat": 43.629, "LL_lon": 3.16878, "UR_lat": 49.3633, "UR_lon": 12.4623,
            "xsize": np.int32(710), "ysize": np.int32(640)})
    return path.read_bytes()


class FakeProviders:
    """Stands in for the aiohttp session. Unknown addresses answer 500."""

    def __init__(self, tmp: Path) -> None:
        self.now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        self.alarms: list[dict] = []
        self.elevation: list = [540.0]
        self.urls: list[str] = []
        scan = self.now - timedelta(minutes=self.now.minute % 5 + 5)
        self.radar = _radar_file(tmp / "cpc.h5", scan)
        self.radar_name = f"cpc{scan:%y%j%H%M}9_00060.001.h5"

    def _hourly(self) -> dict:
        start = self.now.replace(minute=0) - timedelta(hours=1)
        n = 72
        return {"elevation": 600.0, "hourly": {
            "time": [(start + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M") for i in range(n)],
            "temperature_2m": [5.0 + (i % 24) / 4 for i in range(n)],
            "relative_humidity_2m": [80.0] * n, "pressure_msl": [1015.0] * n,
            "precipitation": [0.0] * n, "wind_speed_10m": [3.0] * n,
            "wind_gusts_10m": [6.0] * n, "wind_direction_10m": [220.0] * n,
            "cloud_cover": [100.0] * n, "weather_code": [3] * n, "dew_point_2m": [2.0] * n,
        }}

    def _answer(self, url: str) -> FakeHTTPResponse:
        self.urls.append(url)
        if "/v1/elevation" in url:
            return FakeHTTPResponse(body=json.dumps({"elevation": self.elevation}))
        if "meta.json" in url:
            return FakeHTTPResponse(status=404)
        if "open-meteo" in url:
            return FakeHTTPResponse(body=self._hourly())
        if "wetteralarm" in url:
            return FakeHTTPResponse(body={"meteo_alarms": self.alarms})
        if url.endswith(".h5"):
            return FakeHTTPResponse(body=self.radar, content_type="application/x-hdf5")
        if "ogd-radar-precip" in url:
            base = "https://data.geo.admin.ch/ch.meteoschweiz.ogd-radar-precip/x"
            return FakeHTTPResponse(body={"id": "x", "assets": {
                self.radar_name: {"href": f"{base}/{self.radar_name}"}}})
        return FakeHTTPResponse(status=500)

    def get(self, url, **_):
        return self._answer(str(url))

    def post(self, url, **_):
        return self._answer(str(url))


@pytest.fixture
def config_dir(tmp_path):
    (tmp_path / "custom_components").mkdir()
    os.symlink(ROOT / "custom_components" / DOMAIN, tmp_path / "custom_components" / DOMAIN)
    (tmp_path / "configuration.yaml").write_text(
        "homeassistant:\n  latitude: 46.9\n  longitude: 7.4\n  elevation: 540\n"
        "  time_zone: Europe/Zurich\n  unit_system: metric\n  country: CH\n  currency: CHF\n")
    return tmp_path


@pytest.fixture
def providers(tmp_path, monkeypatch, config_dir):
    for name in [m for m in sys.modules if m == "custom_components" or m.startswith("custom_components.")]:
        del sys.modules[name]
    monkeypatch.syspath_prepend(str(config_dir))
    fake = FakeProviders(tmp_path)
    for module in ("coordinator", "config_flow"):
        monkeypatch.setattr(
            importlib.import_module(f"{PKG}.{module}"), "async_get_clientsession", lambda hass: fake)
    return fake


@pytest_asyncio.fixture
async def hass(config_dir, providers, monkeypatch):
    # Home Assistant arms its blocking-call detector once per process; a
    # second start in the same process must keep the armed one.
    arm = block_async_io.enable
    monkeypatch.setattr(
        block_async_io, "enable", lambda: None if block_async_io._BLOCKED_CALLS.calls else arm())
    core = await bootstrap.async_setup_hass(RuntimeConfig(config_dir=str(config_dir), skip_pip=True))
    assert core is not None and not core.config.recovery_mode
    await core.async_start()
    for entity, value, attrs in (
        ("sensor.t", "4.0", {"unit_of_measurement": "°C", "device_class": "temperature"}),
        ("sensor.h", "75", {"unit_of_measurement": "%", "device_class": "humidity"}),
        ("sensor.p", "1016", {"unit_of_measurement": "hPa", "device_class": "pressure"}),
    ):
        core.states.async_set(entity, value, attrs)
    yield core
    for entry in core.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            await core.config_entries.async_unload(entry.entry_id)
    await core.async_stop(force=True)


@pytest.fixture
def new_entry():
    from types import MappingProxyType

    def _make(data=None, options=None):
        return ConfigEntry(
            domain=DOMAIN, title="SwissWeather Fusion", version=2, minor_version=1,
            data={**ENTRY_DATA, **(data or {})}, options=options or {}, source="user",
            unique_id="46.9481_7.4474", discovery_keys=MappingProxyType({}), subentries_data=None)
    return _make


@pytest.fixture
def no_deprecations(caplog):
    """Fails the test on any Home Assistant complaint about this integration."""
    caplog.set_level(logging.WARNING)
    yield caplog
    pattern = re.compile(r"deprecat|will stop working|stops? working|breaks in|report (this|it) to|"
                         r"blocking call|Detected that custom integration", re.I)
    bad = [r.getMessage() for r in caplog.records if pattern.search(r.getMessage())]
    assert not bad, "\n".join(bad)


def entity(hass, suffix, domain="sensor"):
    from homeassistant.helpers import entity_registry as er

    entry = hass.config_entries.async_entries(DOMAIN)[0]
    entity_id = er.async_get(hass).async_get_entity_id(domain, DOMAIN, f"{entry.entry_id}_{suffix}")
    return hass.states.get(entity_id) if entity_id else None
