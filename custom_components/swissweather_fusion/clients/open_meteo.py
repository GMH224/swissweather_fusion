"""Shared client for ICON-CH1-EPS, ICON-CH2-EPS, and DWD ICON-D2, all via
Open-Meteo's JSON API — free tier needs no key at all; an optional API key
(v0.1.3) switches to their paid/commercial tier for higher rate limits and
dedicated infrastructure. It does NOT make CH1/CH2/D2 refresh more often —
that's fixed by MeteoSwiss/DWD's own model run schedule regardless of
tier.

One client for all three models since they share the same API shape — only
the `models=` parameter differs. See DEVELOPER.md for why this project uses
Open-Meteo rather than MeteoSwiss's own raw GRIB feed (24h retention limit,
heavier parsing) and why ICON-D2 is a Model A blend expert only, never a
trigger source (it reruns every 3h at the source, same as CH1 — an early
poll gets nothing new).

URL-building and response-parsing are pure functions, deliberately separate
from the async I/O, so they're unit-testable without a live network call —
see tests/test_open_meteo.py.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from ..const import (
    OPEN_METEO_METADATA_MODELS,
    OPEN_METEO_METADATA_URL_TEMPLATE,
)
from ..fingerprint import compute_content_fingerprint
from ..provider_validation import valid_elevation_m

import logging

from .http_limits import read_json

_LOGGER = logging.getLogger(__name__)

FREE_HOST = "api.open-meteo.com"
# Confirmed from Open-Meteo's own docs: using an apikey requires this
# customer- prefixed hostname, not just adding the parameter to the
# regular one — a plain apikey= on the free host is silently ignored.
CUSTOMER_HOST = "customer-api.open-meteo.com"

MODEL_PARAM = {
    # Corrected in v0.1.1: these were invented plausible-looking names
    # (icon_ch1_eps/icon_ch2_eps) rather than checked against Open-Meteo's
    # actual docs, causing every CH1/CH2 request to 400. The real values
    # confirmed from open-meteo.com/en/docs/meteoswiss-api:
    "ch1": "meteoswiss_icon_ch1",
    "ch2": "meteoswiss_icon_ch2",
    # dwd_icon_d2 was already correct — matches the dwd_icon_seamless/
    # dwd_icon_eu/dwd_icon_d2 naming pattern confirmed on DWD's own docs
    # page, so this one needed no change.
    "icon_d2": "dwd_icon_d2",
}

# Variables requested for every model — kept identical across CH1/CH2/D2 so
# Model A's blend always has the same measurement set to work with, even
# though the underlying models don't all expose identical native fields.
# v0.2.0: expanded from five variables to seventeen.
#
# The architecture review's governing rule is "do not infer a value when
# an upstream model provides it directly". Until v0.2.0 this client asked
# for five variables and the integration then INFERRED snow from
# temperature and cloud from humidity — guessing at answers ICON was
# willing to state outright.
#
# All of these are free-tier hourly variables on the same request, so the
# expansion costs no extra API calls and no quota. It does cost storage:
# roughly 3.4x the rows per run. See DEVELOPER.md.
HOURLY_VARIABLES = (
    # Class A — learned against the local station
    "temperature_2m",
    "relative_humidity_2m",
    "pressure_msl",
    # Class B — fused, not learned
    "precipitation",
    "rain",
    "showers",
    "snowfall",
    "snow_depth",
    "precipitation_probability",
    "wind_speed_10m",
    "wind_gusts_10m",
    "wind_direction_10m",
    "dew_point_2m",
    "apparent_temperature",
    "cloud_cover",
    "visibility",
    # v0.2.5 — convective and vertical-structure variables.
    #
    # These were the missing half of Model B. const.py and model_b.py
    # both recorded that CAPE "was hoped for but turned out to require a
    # paid tier" — that conclusion was drawn from Meteonomiqs' /forecast2
    # and then carried for several releases without being re-checked
    # against the other providers. Open-Meteo offers CAPE and convective
    # inhibition FREE for all three ICON models, on the same request we
    # already make.
    #
    # Until now Model B had no instability input at all: it was a
    # rain-approach detector using station tendency and upwind radar,
    # with nothing describing whether the atmosphere was actually capable
    # of convection.
    "cape",
    "convective_inhibition",
    # Freezing level is the honest way to decide rain vs snow at a given
    # altitude, replacing a surface-temperature guess.
    "freezing_level_height",
    "snowfall_height",
    "cloud_base",
    "sunshine_duration",
    # Class C — categorical, never averaged
    "weather_code",
)

# v0.2.1: uv_index is requested SEPARATELY from the set above.
#
# It is a documented /v1/forecast hourly variable, but it is a derived
# product rather than a raw model field, and this client restricts each
# request to a single model with &models=. Whether every model accepts it
# is unverified against the live API — and the whole variable list goes in
# one URL, so a rejection would fail the request for that model entirely.
# Three sources dying at once to gain one nice-to-have is a bad trade.
#
# So it is opt-out: requested by default, and OpenMeteoCoordinator retries
# once without the optional set if a request fails permanently. Same
# reasoning as the v0.1.28 CombiPrecip lesson — do not let an unverified
# assumption about a provider take out a working path.
# v0.3.3: solar radiation, for downstream consumers.
#
# Location-level and panel-agnostic on purpose. Global tilted irradiance
# (GTI) is NOT requested: it depends on a panel's tilt and azimuth, and
# that geometry belongs to the consumer, not to the weather model.
# Adding or changing an array must never require touching this
# integration (owner decision, v0.3.3). GHI/DNI/DHI is the standard
# triple any transposition model needs; "direct on the horizontal" is
# derivable as GHI - DHI and is therefore not requested separately.
#
# Averages are over the PRECEDING hour, labelled at the hour's end (the
# 14:00 value covers 13:00-14:00). The _instant variants are the value at
# the labelled time. Both are documented Open-Meteo variables for the
# MeteoSwiss ICON-CH and DWD ICON models; hourly only — ICON-CH1/CH2 are
# published at 1 h resolution, so finer steps would be interpolation.
#
# Optional, like uv_index: a model rejecting one of these must not take
# temperature/humidity/pressure offline mid-trial.
RADIATION_HOURLY_VARIABLES = (
    "shortwave_radiation",
    "direct_normal_irradiance",
    "diffuse_radiation",
    "shortwave_radiation_instant",
    "direct_normal_irradiance_instant",
    "diffuse_radiation_instant",
)
# v0.3.4: cloud cover by layer, for downstream consumers (low
# cloud and fog are what break a radiation forecast,
# and total cover cannot tell a thin high veil from a closed low deck).
#
# ICON-CH1/CH2 and ICON-D2 compute these layers natively (Open-Meteo's
# MeteoSwiss model page lists them as direct model output). Standard WMO
# layer split: low = surface to ~2 km, mid = ~2-6 km, high = above ~6 km.
# Percent, valid AT the labelled hour, like cloud_cover itself.
#
# Optional for the same reason as radiation: a model refusing one of them
# must not take Class A temperature/humidity/pressure offline mid-trial.
CLOUD_LAYER_HOURLY_VARIABLES = (
    "cloud_cover_low",
    "cloud_cover_mid",
    "cloud_cover_high",
)
OPTIONAL_HOURLY_VARIABLES = (
    ("uv_index",) + RADIATION_HOURLY_VARIABLES + CLOUD_LAYER_HOURLY_VARIABLES
)


class OpenMeteoRequestRejected(ValueError):
    """Open-Meteo answered HTTP 400: the request itself was refused.

    v0.3.3. The ONLY error that justifies dropping the optional variable
    set. A 400 is deterministic (an unsupported variable for that model);
    a 503 or a timeout is transient and says nothing about the variables.
    Before v0.3.3 any non-auth error triggered the fallback, so a single
    transient 503 silently removed UV index until Home Assistant restarted.

    Subclasses ValueError so every existing handler, and the health
    classifier ("data" error), treats it exactly as before.
    """

    status = 400


def _base_url(path: str, api_key: Optional[str]) -> str:
    host = CUSTOMER_HOST if api_key else FREE_HOST
    return f"https://{host}{path}"


def build_forecast_url(
    *,
    source: str,
    latitude: float,
    longitude: float,
    api_key: Optional[str] = None,
    include_optional: bool = True,
) -> str:
    """Build the forecast request URL for one of ch1/ch2/icon_d2."""
    if source not in MODEL_PARAM:
        raise ValueError(f"Unknown Open-Meteo source: {source!r}")
    variables = ",".join(
        HOURLY_VARIABLES + (OPTIONAL_HOURLY_VARIABLES if include_optional else ())
    )
    url = (
        f"{_base_url('/v1/forecast', api_key)}?latitude={latitude}&longitude={longitude}"
        f"&hourly={variables}&models={MODEL_PARAM[source]}&timeformat=iso8601"
        # v0.1.5 fix: Open-Meteo defaults wind speed to km/h, but
        # meteoblue's confirmed test response used values (0.94, 1.85,
        # etc.) consistent with m/s, not km/h — a real cross-source unit
        # mismatch, same class of bug as the earlier surface-vs-sea-level
        # pressure issue. Explicitly requesting m/s here to match, rather
        # than converting meteoblue's values, since this is the source
        # whose unit is actually configurable via a URL parameter.
        f"&wind_speed_unit=ms"
        f"&timezone=UTC"
    )
    if api_key:
        url += f"&apikey={api_key}"
    return url


def build_elevation_url(
    *, latitude: float, longitude: float, api_key: Optional[str] = None
) -> str:
    url = f"{_base_url('/v1/elevation', api_key)}?latitude={latitude}&longitude={longitude}"
    if api_key:
        url += f"&apikey={api_key}"
    return url


@dataclass(frozen=True)
class ForecastPoint:
    variable: str
    valid_at: datetime
    value: Optional[float]


@dataclass(frozen=True)
class ParsedForecast:
    issued_at: datetime
    points: list[ForecastPoint]
    # v0.1.15: the model grid cell's own elevation, confirmed present as a
    # top-level field in every real Open-Meteo response (not per-hour,
    # per-query — one number for the whole response). This is what makes
    # the lapse-rate pre-correction in models/model_a.py usable: without
    # knowing the grid's own elevation, there's nothing to compare the
    # configured actual elevation against.
    grid_elevation_m: Optional[float] = None
    # v0.1.19 fix: names of hourly variables whose value array length
    # didn't match the "time" axis length. Previously `zip(times, values)`
    # would silently stop at the shorter of the two with no signal
    # anywhere that it happened, hiding provider regressions/malformed
    # responses behind what still looked like a normal, if slightly
    # short, forecast. The mismatched variable's points for the
    # unmatched tail are simply not included (same truncation as before —
    # this field only adds visibility, it doesn't change what data is
    # kept), so callers (the coordinator) can log/record a diagnostic
    # event instead of the mismatch being invisible.
    array_length_mismatches: tuple[str, ...] = ()
    # v0.1.19: deterministic content hash of the hourly time/value series
    # — see _compute_run_fingerprint and parse_forecast_response's
    # docstring. Used by OpenMeteoCoordinator to detect an unchanged
    # upstream run instead of the always-advancing issued_at.
    run_fingerprint: Optional[str] = None


# Maps Open-Meteo's hourly response keys back to this project's internal
# measurement names (matching bucket_stats.measurement and
# forecast_snapshots.variable).
_VARIABLE_NAME_MAP = {
    "temperature_2m": "temperature",
    # v0.2.0 additions. Names on the right are the project's common
    # vocabulary, defined once in forecast_parameters.PARAMETERS.
    "rain": "rain",
    "showers": "showers",
    "snowfall": "snowfall",
    "snow_depth": "snow_depth",
    "precipitation_probability": "precip_probability",
    "wind_gusts_10m": "wind_gust_speed",
    "wind_direction_10m": "wind_bearing",
    "dew_point_2m": "dew_point",
    "apparent_temperature": "apparent_temperature",
    "cloud_cover": "cloud_coverage",
    "visibility": "visibility",
    "weather_code": "weather_code",
    "uv_index": "uv_index",
    # v0.2.5
    "cape": "cape",
    "convective_inhibition": "convective_inhibition",
    "freezing_level_height": "freezing_level_height",
    "snowfall_height": "snowfall_height",
    "cloud_base": "cloud_base",
    "sunshine_duration": "sunshine_duration",
    "relative_humidity_2m": "humidity",
    # v0.1.2 fix: was surface_pressure (pressure at the source's own grid
    # elevation), which doesn't match what SRF/meteoblue/the local station
    # report — all of those use sea-level-adjusted pressure. Blending
    # surface pressure from some sources with sea-level pressure from
    # others isn't just "a bit off", it's mixing two different physical
    # quantities (they differ by ~12 hPa per 100m of elevation) — the
    # 966.2 hPa reading that prompted this fix matches uncorrected surface
    # pressure at a few hundred meters' elevation almost exactly.
    "pressure_msl": "pressure",
    "precipitation": "precip",
    "wind_speed_10m": "wind_speed",
}

# v0.3.3: radiation names. Kept OUT of _VARIABLE_NAME_MAP deliberately,
# because _compute_run_fingerprint hashes exactly that map's variables.
# Adding these to it would change every model's fingerprint at upgrade,
# make the current upstream run look new, store it a second time and fold
# the same forecast errors into the Class A learning twice — mid-trial.
# Parsed and stored like any other variable; just not part of run
# identity (a new upstream run always changes the core variables too).
_RADIATION_VARIABLE_NAME_MAP = {
    "shortwave_radiation": "ghi",
    "direct_normal_irradiance": "dni",
    "diffuse_radiation": "dhi",
    "shortwave_radiation_instant": "ghi_instant",
    "direct_normal_irradiance_instant": "dni_instant",
    "diffuse_radiation_instant": "dhi_instant",
}
# v0.3.4: cloud layers. Kept out of _VARIABLE_NAME_MAP for exactly the
# reason the radiation names are: that map defines run identity, and
# extending it would make the current upstream run of every model look
# new at upgrade and double-count it in the Class A learning.
_CLOUD_LAYER_VARIABLE_NAME_MAP = {
    "cloud_cover_low": "cloud_coverage_low",
    "cloud_cover_mid": "cloud_coverage_mid",
    "cloud_cover_high": "cloud_coverage_high",
}
_PARSED_VARIABLE_NAME_MAP = {
    **_VARIABLE_NAME_MAP,
    **_RADIATION_VARIABLE_NAME_MAP,
    **_CLOUD_LAYER_VARIABLE_NAME_MAP,
}


def _compute_run_fingerprint(hourly: dict[str, Any]) -> str:
    """A deterministic identity for "this specific set of hourly values",
    independent of wall-clock poll time — see parse_forecast_response's
    docstring and the v0.1.19 fix note on OpenMeteoCoordinator for why
    this exists. Built only from the "time" axis plus the variables this
    project actually maps (_VARIABLE_NAME_MAP), sorted deterministically,
    so it isn't sensitive to unrelated response fields (e.g. irrelevant
    metadata) or to Open-Meteo's own key ordering.

    v0.1.23: now a thin wrapper around the shared fingerprint.py helper
    (also used by Meteoblue and SRF, see fingerprint.py's module
    docstring) instead of a locally-duplicated hash routine. The actual
    hash inputs/algorithm are unchanged, so existing persisted
    fingerprints from before this refactor remain valid.
    """
    fingerprint_source = {"time": hourly.get("time", [])}
    for open_meteo_key in _VARIABLE_NAME_MAP:
        if open_meteo_key in hourly:
            fingerprint_source[open_meteo_key] = hourly[open_meteo_key]
    return compute_content_fingerprint(fingerprint_source)


def _parse_utc(value: str) -> datetime:
    """Parse a provider timestamp to an aware UTC datetime.

    v0.1.24 fix (P1-25) — see the same helper in clients/meteoblue.py for
    the full reasoning. Short version: fromisoformat(s).replace(tzinfo=utc)
    is correct only for naive input; on aware input it changes the
    instant the value represents.
    """
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is not None:
        return parsed.astimezone(timezone.utc)
    return parsed.replace(tzinfo=timezone.utc)


def parse_forecast_response(payload: dict[str, Any]) -> ParsedForecast:
    """Parse Open-Meteo's JSON response into a flat list of forecast points.

    `issued_at` uses Open-Meteo's own current time as a stand-in for the
    true model run/reference time — Open-Meteo doesn't surface the
    upstream model's exact reference time in this response shape, so the
    lead-time bucket derivation (model_a.derive_lead_time_bucket) treats
    "time of this successful poll" as issued_at. This is a deliberate
    simplification worth revisiting if lead-time bucketing looks wrong
    against real accuracy data once the system is running.

    **v0.1.19 fix (DEF-02)**: because `issued_at` is always
    `datetime.now(timezone.utc)`, the coordinator's old dedup check
    (`parsed.issued_at <= previous_issued`) could essentially never be
    true — every poll looked like a brand-new model run even when the
    upstream data hadn't changed at all, inflating forecast_snapshots and
    learning samples. `run_fingerprint` is a hash of the actual returned
    time/value series (see _compute_run_fingerprint), so the coordinator
    can now detect "nothing changed since last poll" by comparing content,
    not an always-advancing poll timestamp.
    """
    hourly = payload.get("hourly", {})
    times = hourly.get("time", [])
    issued_at = datetime.now(timezone.utc)
    grid_elevation_m = valid_elevation_m(payload.get("elevation"))
    run_fingerprint = _compute_run_fingerprint(hourly)

    points: list[ForecastPoint] = []
    mismatches: list[str] = []
    for open_meteo_key, internal_name in _PARSED_VARIABLE_NAME_MAP.items():
        values = hourly.get(open_meteo_key)
        if values is None:
            continue
        # v0.1.19 fix: `zip(times, values)` alone silently stops at the
        # shorter of the two arrays with no signal anywhere that it
        # happened — a provider regression or a malformed/partial
        # response would just look like a normal, slightly-short
        # forecast. Recording the mismatch here (see
        # ParsedForecast.array_length_mismatches) lets the coordinator
        # log a warning and record a diagnostics event instead. The
        # truncation behavior itself is unchanged (still pairs by index,
        # front-aligned) — this only adds visibility.
        if len(values) != len(times):
            mismatches.append(internal_name)
        for t_str, value in zip(times, values):
            # v0.1.24 fix (P1-25): .replace(tzinfo=...) relabels without
            # converting, so an already-aware timestamp would be shifted
            # by its offset rather than converted. See _parse_utc.
            valid_at = _parse_utc(t_str)
            points.append(
                ForecastPoint(variable=internal_name, valid_at=valid_at, value=value)
            )
    return ParsedForecast(
        issued_at=issued_at,
        points=points,
        grid_elevation_m=grid_elevation_m,
        array_length_mismatches=tuple(mismatches),
        run_fingerprint=run_fingerprint,
    )


def parse_elevation_response(payload: dict[str, Any]) -> Optional[float]:
    elevations = payload.get("elevation")
    if not isinstance(elevations, (list, tuple)) or not elevations:
        return None
    return valid_elevation_m(elevations[0])


def extract_error_reason(payload: dict[str, Any]) -> Optional[str]:
    """Open-Meteo's error responses include a human-readable "reason"
    field (e.g. "Cannot initialize model from invalid String value
    icon_ch1_eps for key models") — surfacing this instead of just an
    HTTP status code is exactly what would have made the wrong model
    identifier bug (v0.1.1) immediately obvious in the logs, rather than a
    bare "400, message='Bad Request'" with no indication of which
    parameter was wrong.
    """
    if payload.get("error"):
        return payload.get("reason")
    return None


# ---------------------------------------------------------------------------
# Async I/O — thin wrapper, kept separate from the pure functions above.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ModelMetadata:
    """One model's run timing, from Open-Meteo's metadata endpoint.

    v0.3.0 (W0/ARC-04). Only the fields this project actually reads are
    kept; the endpoint returns more (grid CRS, chunk length) and Open-Meteo
    documents that it will return more still in future. Ignoring the rest
    rather than storing it wholesale keeps redaction review bounded.
    """

    model: str
    run_initialised_at: datetime
    run_available_at: Optional[datetime]
    update_interval: Optional[timedelta]
    fetched_at: datetime

    @property
    def publication_lag(self) -> Optional[timedelta]:
        """How long after initialisation the run became fetchable.

        The number ARC-04 is about. Measured live on 2026-09-10 at 5h09m
        for AROME HD against 1h56m for ICON-CH1 — a spread wide enough
        that treating poll time as run time mis-grades one source against
        another by hours.
        """
        if self.run_available_at is None:
            return None
        return self.run_available_at - self.run_initialised_at


def build_metadata_url(model: str, api_key: Optional[str] = None) -> str:
    host = CUSTOMER_HOST if api_key else FREE_HOST
    return OPEN_METEO_METADATA_URL_TEMPLATE.format(host=host, model=model)


def parse_metadata_response(model: str, payload: dict[str, Any]) -> Optional[ModelMetadata]:
    """Parse a metadata response, or return None if it is not one.

    Returns None rather than raising on a missing or unparseable
    initialisation time. The caller treats None as "no run time
    available", which is the same state SRF and meteoblue are permanently
    in, so the degradation path is one that already exists and is already
    exercised — not a new branch that only runs when something breaks.
    """
    raw = payload.get("last_run_initialisation_time")
    if raw is None:
        return None
    try:
        initialised = datetime.fromtimestamp(int(raw), timezone.utc)
    except (TypeError, ValueError, OSError, OverflowError):
        return None

    available: Optional[datetime] = None
    raw_available = payload.get("last_run_availability_time")
    if raw_available is not None:
        try:
            available = datetime.fromtimestamp(int(raw_available), timezone.utc)
        except (TypeError, ValueError, OSError, OverflowError):
            available = None

    interval: Optional[timedelta] = None
    raw_interval = payload.get("update_interval_seconds")
    if raw_interval is not None:
        try:
            seconds = int(raw_interval)
        except (TypeError, ValueError):
            seconds = 0
        if seconds > 0:
            interval = timedelta(seconds=seconds)

    return ModelMetadata(
        model=model,
        run_initialised_at=initialised,
        run_available_at=available,
        update_interval=interval,
        fetched_at=datetime.now(timezone.utc),
    )


class OpenMeteoClient:
    """Requires an aiohttp.ClientSession, normally HA's shared session via
    homeassistant.helpers.aiohttp_client.async_get_clientsession(hass).

    api_key is optional — leave it unset for the free tier (the default,
    no account needed). See the module docstring for what a key actually
    changes (rate limits/infrastructure, not model freshness).
    """

    def __init__(self, session: Any, api_key: Optional[str] = None) -> None:
        self._session = session
        self._api_key = api_key

    async def async_fetch_forecast(
        self,
        *,
        source: str,
        latitude: float,
        longitude: float,
        include_optional: bool = True,
    ) -> ParsedForecast:
        import aiohttp

        url = build_forecast_url(
            source=source, latitude=latitude, longitude=longitude,
            api_key=self._api_key, include_optional=include_optional,
        )
        # v0.1.14: none of this client's HTTP calls had an explicit
        # timeout — an outside code review caught this directly against
        # the source (confirmed real: only srf.py had one, from the
        # v0.1.6 fix). Same 30s bound as SRF, for the same reason: a
        # stalled connection should raise something catchable, not hang
        # the coordinator's await indefinitely.
        async with self._session.get(
            url, timeout=aiohttp.ClientTimeout(total=30)
        ) as resp:
            if resp.status == 400:
                # Read the body before raise_for_status discards it — this
                # is what should have caught the v0.1.1 wrong-model-name
                # bug immediately instead of a bare "400 Bad Request".
                #
                # v0.3.3: always raises OpenMeteoRequestRejected for a
                # 400, with or without a readable reason, so the
                # coordinator can tell "variable refused" from "server
                # briefly unavailable". A non-JSON 400 body used to escape
                # as an unrelated JSON decode error.
                try:
                    error_payload = await read_json(resp)
                except Exception:  # noqa: BLE001 - body is optional detail
                    error_payload = {}
                reason = (
                    extract_error_reason(error_payload)
                    if isinstance(error_payload, dict) else None
                )
                raise OpenMeteoRequestRejected(
                    f"Open-Meteo rejected the request: {reason or 'HTTP 400'}"
                )
            resp.raise_for_status()
            payload = await read_json(resp)
        return parse_forecast_response(payload)

    async def async_fetch_elevation(
        self, *, latitude: float, longitude: float
    ) -> Optional[float]:
        import aiohttp

        url = build_elevation_url(latitude=latitude, longitude=longitude, api_key=self._api_key)
        async with self._session.get(
            url, timeout=aiohttp.ClientTimeout(total=30)
        ) as resp:
            resp.raise_for_status()
            payload = await read_json(resp)
        return parse_elevation_response(payload)

    async def async_fetch_model_metadata(
        self, source: str
    ) -> Optional[ModelMetadata]:
        """Fetch one model's run timing. Never raises.

        **v0.3.0 (W0/ARC-04).** Returns None for any failure — unknown
        source, HTTP error, wrong shape, timeout, or a URL that turns out
        not to exist. That is deliberate and it is the single most
        important property of this method.

        The metadata endpoint is an *enhancement* to lead-time
        attribution, not a dependency of it. If it is unavailable, rows
        keep the 'poll' basis and the integration behaves exactly as
        v0.2.8 did. Letting a metadata failure propagate would mean a
        change to a free, optional, non-rate-limited side-channel could
        take down forecast collection — trading a real capability for a
        measurement refinement, which is the wrong way round.

        This matters more than usual here because the request path is the
        one constant in this release that was not verified against a live
        call (see const.py: OPEN_METEO_METADATA_URL_TEMPLATE). If it is
        wrong, this returns None forever and nothing else changes.

        Open-Meteo documents metadata calls as not counted against
        request limits, so the ten-second timeout is about not blocking a
        cycle rather than about quota.
        """
        import aiohttp

        model = OPEN_METEO_METADATA_MODELS.get(source)
        if model is None:
            return None
        url = build_metadata_url(model, self._api_key)
        try:
            async with self._session.get(
                url, timeout=aiohttp.ClientTimeout(total=10)
            ) as resp:
                if resp.status != 200:
                    _LOGGER.debug(
                        "Open-Meteo metadata for %s returned HTTP %s; "
                        "lead times stay poll-relative",
                        source, resp.status,
                    )
                    return None
                payload = await read_json(resp, content_type=None)
        except Exception as err:  # noqa: BLE001 - see docstring
            _LOGGER.debug(
                "Open-Meteo metadata fetch for %s failed (%s); "
                "lead times stay poll-relative", source, err,
            )
            return None
        if not isinstance(payload, dict):
            return None
        return parse_metadata_response(model, payload)
