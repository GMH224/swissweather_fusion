"""Coordinators for SwissWeather Fusion.

Home Assistant's DataUpdateCoordinator is built around one polling interval
per instance — this project has several genuinely different cadences
(continuous 5-min CombiPrecip, metadata-driven CH1/CH2/D2, a seasonal
meteoblue schedule, a daily Meteonomiqs keep-alive plus event-triggered
bonus calls), so this file has several coordinator classes rather than one,
each owning the schedule that actually fits its source. See DEVELOPER.md
for the full per-source reasoning; this file is the wiring, not the "why".

All blocking storage calls go through hass.async_add_executor_job() —
storage/db.py is deliberately synchronous and framework-independent (see
its own docstring), so this is the one place that bridges it to HA's event
loop.
"""
from __future__ import annotations

import asyncio
import json
import math
import logging
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .clients.combiprecip import CombiPrecipClient
from .clients.meteoblue import BonusCallTracker, MeteoblueClient, should_fire_scheduled_call
from .clients.meteonomiqs import AnnualCallBudget, MeteonomiqsClient, needs_keepalive_call
from .clients.open_meteo import (
    OPTIONAL_HOURLY_VARIABLES,
    OpenMeteoClient,
    OpenMeteoRequestRejected,
)
from .clients.srf import SrfClient
from .clients import meteoswiss_smn as smn
from .clients.wetteralarm import (
    WeatherWarning,
    parse_all_alarms,
    WetterAlarmClient,
    find_nearest_poi,
    load_poi_index,
)
from .health import SourceHealth, classify_exception
from .const import (
    PERSISTENCE_FIT_LEADS,
    PERSISTENCE_WINDOW_DAYS,
    SOURCE_SRF,
    MIN_SAMPLES_TO_TRUST_BUCKET,
    BLEND_COMPARISON_LEAD_HOURS,
    BLEND_COMPARISON_MAX_ROWS,
    BLEND_COMPARISON_MIN_SAMPLES,
    BLEND_VERIFICATION_LEAD_HOURS,
    LEAD_TIME_BASIS_POLL,
    LEAD_TIME_BASIS_RUN,
    MODEL_METADATA_REFRESH_INTERVAL,
    FRESHNESS_MAX_BOOST,
    FRESHNESS_MIN_FACTOR,
    FRESHNESS_OVERDUE_FLOOR,
    FRESHNESS_OVERDUE_MULTIPLE,
    SOURCE_BLEND,
    SOURCE_UPDATE_CADENCE,
    SOURCE_WETTERALARM,
    WETTERALARM_LOOKAHEAD,
    WETTERALARM_MAX_POI_DISTANCE_KM,
    WETTERALARM_POLL_INTERVAL,
    REFERENCE_STATION_CANDIDATES,
    REFERENCE_STATION_MAX_DISTANCE_KM,
    REFERENCE_STATION_META_REFRESH,
    REFERENCE_STATION_RECENT_WINDOW,
    REFERENCE_STATION_POLL_INTERVAL,
    SOURCE_REFERENCE_STATION,
    PRESSURE_PLAUSIBLE_MAX_HPA,
    PRESSURE_PLAUSIBLE_MIN_HPA,
    STATION_REFERENCE_TOLERANCES,
    METEOBLUE_ANNUAL_CALL_BUDGET,
    METEOBLUE_SCHEDULED_RETRY_COOLDOWN,
    METEONOMIQS_NOWCAST_TARGET_WINDOW,
    STORM_FOLLOW_UP_WINDOW,
    STORM_RECONCILIATION_INTERVAL,
    STORM_RECONCILIATION_MIN_PROBABILITY,
    V0_PRESSURE_DROP_HPA_THRESHOLD,
    RADAR_PRECIP_ACCUM_MM_THRESHOLD,
    ALL_FORECAST_SOURCES,
    METEONOMIQS_ANNUAL_CALL_BUDGET,
    METEONOMIQS_FORECAST_CALL_HOUR_LOCAL,
    METEONOMIQS_FORECAST_SEASON_MONTHS,
    METEONOMIQS_HOURLY_VARIABLE_PREFIX,
    METEONOMIQS_KEEPALIVE_MAX_DAYS_BETWEEN_CALLS,
    METEONOMIQS_MAX_BONUS_CALLS_PER_EVENT,
    MODEL_B_SCORING_INTERVAL,
    OPEN_METEO_CHECK_INTERVAL,
    RETENTION_CHECK_INTERVAL,
    SOURCE_CH1,
    SOURCE_CH2,
    SOURCE_ICON_D2,
    SRF_POLL_INTERVAL,
    STATION_POLL_INTERVAL,
    STORM_PREDICTION_UPPER_CROSSING_THRESHOLD,
    UPWIND_BEARING_DEGREES,
    UPWIND_DISTANCES_KM,
    UPWIND_POINT_LABELS,
)
from .models import model_b
from .redaction import redact_error_text, redact_secret_values
from . import provider_validation, unit_conversion
from .forecast_parameters import RADIATION_TRIPLES
from .storage.db import SwissWeatherDB

_LOGGER = logging.getLogger(__name__)


def _log_late_failure(future: asyncio.Future) -> None:
    """v0.3.6: retrieve and log the outcome of a shielded background write."""
    if future.cancelled():
        return
    err = future.exception()
    if err is not None:
        _LOGGER.warning("Background database write failed: %r", err)


class _SingleFlight:
    """At most one job of a kind in flight; a timeout never abandons it.

    **v0.3.6.** `asyncio.timeout` around `await async_add_executor_job(...)`
    cancels the AWAIT, not the job: the executor thread carries on and
    keeps the database lock. A real installation showed what follows. The
    next cycle queued a second job behind the first, timed out too, queued
    a third — and the blend, learning and station coordinators all failed
    together for hours while the threads drained one by one, with the
    weather entity "unavailable" throughout.

    This helper makes the two halves explicit:

    * the job is awaited through `asyncio.shield`, so a timeout reports
      the slow cycle but the job still runs to completion and its work is
      not thrown away half-done;
    * while it runs, `busy` is True and the caller does not start another
      one — it serves its last result or skips the cycle instead.

    A job that ends with an exception after its caller has stopped
    waiting has that exception retrieved and logged here, so it is never
    silently lost (and asyncio never warns that it was not retrieved).
    """

    def __init__(self, name: str) -> None:
        self._name = name
        self._future: Optional[asyncio.Future] = None

    @property
    def busy(self) -> bool:
        return self._future is not None and not self._future.done()

    def start(self, awaitable: Any) -> asyncio.Future:
        if self.busy:
            raise RuntimeError(f"{self._name}: previous job still running")
        future = asyncio.ensure_future(awaitable)
        self._future = future
        future.add_done_callback(self._retrieve)
        return future

    def _retrieve(self, future: asyncio.Future) -> None:
        if future.cancelled():
            return
        err = future.exception()
        if err is not None:
            _LOGGER.debug("%s job ended with %r", self._name, err)

    async def wait(self, future: asyncio.Future, timeout: float) -> Any:
        async with asyncio.timeout(timeout):
            return await asyncio.shield(future)


class OpenMeteoCoordinator(DataUpdateCoordinator):
    """Handles CH1, CH2, and ICON-D2 — one coordinator since they share the
    same API and the same "check before fetching" logic. Polls frequently
    (OPEN_METEO_CHECK_INTERVAL) but only actually performs a forecast fetch
    for a given model when that model's own run schedule suggests fresh
    data should be available — see DEVELOPER.md for why a fixed buffer was
    replaced with this check.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        db: SwissWeatherDB,
        latitude: float,
        longitude: float,
        api_key: Optional[str] = None,
        *,
        diagnostics: Any = None,
        actual_elevation_m: Optional[float] = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name="swissweather_fusion_open_meteo",
            update_interval=OPEN_METEO_CHECK_INTERVAL,
        )
        self._db = db
        self._latitude = latitude
        self._longitude = longitude
        self._diagnostics = diagnostics
        # v0.1.15 fix: apply_lapse_rate_precorrection existed and was
        # tested since early in this project, but nothing ever called it
        # — confirmed by an outside code review as unused configuration.
        # Applied here specifically, to Open-Meteo's temperature values,
        # since Open-Meteo's response confirmed includes the model grid
        # cell's own elevation as a top-level field — the one piece of
        # data the correction actually needs and the only source this
        # project has confirmed elevation data for. Not applied to
        # SRF/meteoblue/Meteonomiqs, since their responses' own grid/
        # station elevation isn't currently captured.
        self._actual_elevation_m = actual_elevation_m
        # v0.1.24 (P1-03): retained rather than constructed-and-discarded,
        # so exception text can be scrubbed of it before it reaches a log
        # or a diagnostics record.
        self._api_key = api_key
        # v0.2.1: uv_index is requested opt-out. If a source rejects the
        # optional variable set we stop asking that source for it, rather
        # than letting one nice-to-have variable take the source offline.
        #
        # v0.3.3: now genuinely PER SOURCE, as the sentence above always
        # said. It was a single bool, so one model refusing the optional
        # set removed it from all three. With solar radiation in the
        # optional set, one model lacking a radiation field would have
        # silently cost every model its radiation. Missing keys default to
        # True (a source not yet seen still asks for the optional set).
        self._include_optional_variables: dict[str, bool] = {}
        self._client = OpenMeteoClient(async_get_clientsession(hass), api_key=api_key)
        self._last_issued_at: dict[str, datetime] = {}
        # v0.1.19 fix (DEF-02): issued_at alone couldn't detect an
        # unchanged upstream run (see open_meteo.py's docstring) — this
        # tracks the last actually-stored run's content fingerprint per
        # source so a repeated identical poll can be recognized and
        # skipped, the way the dedup check was always meant to behave.
        #
        # v0.1.23 fix (L-06): this in-memory cache is now only a
        # same-session fast path — the durable source of truth is
        # SwissWeatherDB.get/set_provider_run_fingerprint(). Previously
        # this dict was the ONLY copy of that state, reset to empty on
        # every Home Assistant restart/reload, so a restart made an
        # unchanged upstream run look "new" again and re-store it. Each
        # source's entry is lazily loaded from the DB the first time it's
        # needed after (re)start — see _get_persisted_fingerprint below.
        self._last_run_fingerprint: dict[str, Optional[str]] = {}
        self._fingerprint_loaded_from_db: set[str] = set()
        # One health tracker per model, not one for the whole coordinator —
        # CH1 can fail while CH2/D2 succeed (e.g. a MeteoSwiss-side issue
        # specific to one model), and that distinction is exactly what
        # makes per-source diagnostics useful rather than just knowing
        # "Open-Meteo is having a bad day".
        self.health: dict[str, SourceHealth] = {
            SOURCE_CH1: SourceHealth(),
            SOURCE_CH2: SourceHealth(),
            SOURCE_ICON_D2: SourceHealth(),
        }
        # v0.3.0 (W0/ARC-04): last known run initialisation time per
        # source, refreshed at most once per MODEL_METADATA_REFRESH_INTERVAL.
        # Purely in-memory and deliberately not persisted: a stale run time
        # is worse than no run time, and after a restart the next refresh
        # is at most an hour away. Missing entries mean 'poll' basis, which
        # is exactly what SRF and meteoblue permanently use.
        self._model_metadata: dict[str, Any] = {}
        self._model_metadata_fetched: dict[str, datetime] = {}

    def _secret_values(self) -> list[str]:
        """Values that must never appear in a log line or diagnostics
        record for this coordinator (v0.1.24, P1-03)."""
        return [v for v in (self._api_key,) if v]

    async def _get_persisted_fingerprint(self, source: str) -> Optional[str]:
        """v0.1.23 fix (L-06): lazily loads this source's last-stored run
        fingerprint from durable storage exactly once per coordinator
        lifetime (i.e. once per HA restart/reload), then relies on the
        in-memory cache for every subsequent cycle — avoiding a DB round
        trip on every single poll while still surviving a restart."""
        if source not in self._fingerprint_loaded_from_db:
            persisted = await self.hass.async_add_executor_job(
                self._db.get_provider_run_fingerprint, source
            )
            if persisted is not None:
                self._last_run_fingerprint[source] = persisted
            self._fingerprint_loaded_from_db.add(source)
        return self._last_run_fingerprint.get(source)

    async def _get_model_metadata(self, source: str) -> Optional[Any]:
        """This source's current run metadata, refreshed at most hourly.

        v0.3.0 (W0/ARC-04). Returns None whenever the run time is
        unknown for any reason — the source has no metadata endpoint, the
        fetch failed, or the URL is wrong. Callers treat None as "record
        this row on the poll basis", which is v0.2.8's behaviour.
        """
        from .models import model_a as _ma

        now = _ma.utcnow()
        last = self._model_metadata_fetched.get(source)
        if last is not None and (now - last) < MODEL_METADATA_REFRESH_INTERVAL:
            return self._model_metadata.get(source)

        metadata = await self._client.async_fetch_model_metadata(source)
        self._model_metadata_fetched[source] = now

        # v0.3.1 (SWF-ICS-050), CRITICAL to get right: the FAILURE is
        # cached too.
        #
        # This method used to update the fetch timestamp on every attempt
        # while only overwriting the cached value on success. A failing
        # endpoint therefore kept returning the previous run's
        # initialisation time indefinitely, refreshing its own staleness
        # clock once an hour and never clearing — and the docstring
        # claimed it returned None when the run time was unknown. It
        # returned a stale value presented as authoritative, which is the
        # precise failure ARC-04 exists to prevent, reproduced inside the
        # fix for ARC-04.
        #
        # Clearing on failure is the conservative direction: a row marked
        # 'poll' understates what is known, and a row marked 'run' against
        # a run that ended hours ago misstates it. Only one of those two
        # errors is detectable later.
        if metadata is None:
            self._model_metadata.pop(source, None)
            return None

        self._model_metadata[source] = metadata
        return metadata

    async def _async_update_data(self) -> dict[str, Any]:
        from .models import model_a

        results: dict[str, Any] = {}
        # v0.1.24 (P1-01): tracked across the loop, raised only after it.
        auth_failure: Optional[str] = None
        for source in (SOURCE_CH1, SOURCE_CH2, SOURCE_ICON_D2):
            start = time.monotonic()
            try:
                # v0.1.14: an outer backstop timeout, per source — same
                # defense-in-depth reasoning as SRF's existing one (v0.1.6),
                # applied here after an outside code review confirmed most
                # coordinators had no equivalent protection at all.
                async with asyncio.timeout(60):
                    parsed = await self._client.async_fetch_forecast(
                        source=source,
                        latitude=self._latitude,
                        longitude=self._longitude,
                        include_optional=self._include_optional_variables.get(source, True),
                    )
            except Exception as err:  # noqa: BLE001
                duration_ms = (time.monotonic() - start) * 1000
                kind = self.health[source].record_error(err, duration_ms=duration_ms)
                # v0.1.24 fix (P1-03): aiohttp's exception str() includes
                # the full request URL, and this client embeds the API
                # key directly in that URL (&apikey=...). Logging the raw
                # exception therefore wrote the real key into Home
                # Assistant's core log at WARNING level, where it is
                # readable by anyone with log access and gets included in
                # pasted troubleshooting output.
                safe_err = redact_secret_values(str(err), secrets=self._secret_values())
                _LOGGER.warning(
                    "Open-Meteo fetch failed for %s (%s error): %s", source, kind, safe_err
                )
                if self._diagnostics is not None:
                    self._diagnostics.record(
                        source=source, event_type="poll_failure", detail=safe_err
                    )
                if kind == "auth":
                    auth_failure = safe_err
                # v0.2.2 fix (SWF-021-009): the fallback this flag exists
                # for is now actually wired. v0.2.1 set
                # _include_optional_variables and never read it, so the
                # protection described in its own comment did not exist:
                # if a model rejected uv_index, all three Open-Meteo
                # sources simply failed forever.
                #
                # A rejected request (HTTP 400) while carrying optional
                # variables is the signature of a refused variable name.
                # Drop the optional set for THAT source and keep its core
                # variables working.
                #
                # v0.3.3 fix: this used to trigger on any "data"
                # classification — which includes HTTP 503 and timeouts.
                # The user's own diagnostics show 503s on all three
                # models; each one permanently removed UV index until
                # Home Assistant restarted, and would now have removed
                # solar radiation too. Transient errors say nothing about
                # the variables, so only a 400 counts.
                if (
                    isinstance(err, OpenMeteoRequestRejected)
                    and self._include_optional_variables.get(source, True)
                ):
                    _LOGGER.warning(
                        "Open-Meteo rejected the request for %s while optional "
                        "variables (%s) were included; retrying %s without them "
                        "from now on. UV index and solar radiation from this "
                        "model will be unavailable until Home Assistant restarts.",
                        source, ", ".join(OPTIONAL_HOURLY_VARIABLES), source,
                    )
                    self._include_optional_variables[source] = False
                    if self._diagnostics is not None:
                        self._diagnostics.record(
                            source=source, event_type="optional_variables_dropped",
                            detail=safe_err,
                        )
                continue
            duration_ms = (time.monotonic() - start) * 1000
            self.health[source].record_success(duration_ms=duration_ms)
            if self._diagnostics is not None:
                self._diagnostics.record(
                    source=source, event_type="poll_success",
                    detail=f"{len(parsed.points)} points",
                )

            # v0.1.19 fix (DEF-02): previously compared parsed.issued_at
            # to the last stored issued_at, but issued_at is always
            # datetime.now(timezone.utc) — it only ever increases, so
            # that comparison could essentially never suppress a repeat
            # poll of an unchanged upstream run. Now compares a content
            # fingerprint of the actual returned series instead (see
            # open_meteo.py's parse_forecast_response), which is stable
            # across polls when nothing has actually changed upstream.
            previous_fingerprint = await self._get_persisted_fingerprint(source)
            if (
                previous_fingerprint is not None
                and parsed.run_fingerprint == previous_fingerprint
            ):
                # No new run since last successful fetch — nothing to store.
                #
                # v0.2.2 fix (SWF-021-014): the source is still REPORTED.
                # Omitting it from `results` made the coordinator claim
                # the source was unavailable when its data is healthy and
                # already persisted — an inconsistent public state
                # contract that any future entity or diagnostic reading
                # .data would misread. Nothing new is written; only the
                # reporting changes.
                results[source] = parsed
                continue
            self._last_issued_at[source] = parsed.issued_at

            if parsed.array_length_mismatches and self._diagnostics is not None:
                # v0.1.19 fix: surface Open-Meteo array-length mismatches
                # (a variable's value array shorter/longer than the time
                # axis, previously silently truncated by zip()) instead of
                # letting them pass with no trace anywhere.
                self._diagnostics.record(
                    source=source, event_type="parse_warning",
                    detail=(
                        "hourly array length mismatch for: "
                        + ", ".join(parsed.array_length_mismatches)
                    ),
                )
            if parsed.array_length_mismatches:
                _LOGGER.warning(
                    "Open-Meteo %s: hourly array length mismatch for %s — "
                    "the shorter array's tail was truncated silently by "
                    "design (see open_meteo.py), this is just visibility.",
                    source,
                    ", ".join(parsed.array_length_mismatches),
                )

            # v0.1.15 fix: wires apply_lapse_rate_precorrection into the
            # actual blend path — see __init__'s comment for the full
            # story. Only applied to temperature, and only when both the
            # grid's own elevation (from this response) and the
            # configured actual elevation are known; otherwise values
            # pass through unchanged, same as before this fix existed.
            grid_elevation = parsed.grid_elevation_m
            apply_correction = (
                grid_elevation is not None and self._actual_elevation_m is not None
            )
            # v0.3.0 (W0/ARC-04): stamp each row with the model run it
            # came from, where the provider says so. issued_at keeps its
            # existing meaning (first seen) because freshness_factor and
            # the fingerprint dedup both want observation time.
            metadata = await self._get_model_metadata(source)
            run_iso = (
                metadata.run_initialised_at.isoformat()
                if metadata is not None else None
            )
            basis = (
                LEAD_TIME_BASIS_RUN if run_iso is not None
                else LEAD_TIME_BASIS_POLL
            )
            rows = []
            for point in parsed.points:
                value = point.value
                if apply_correction and point.variable == "temperature" and value is not None:
                    value = model_a.apply_lapse_rate_precorrection(
                        raw_temperature=value,
                        source_grid_elevation_m=grid_elevation,
                        actual_elevation_m=self._actual_elevation_m,
                    )
                rows.append(
                    (
                        source,
                        parsed.issued_at.isoformat(),
                        point.valid_at.isoformat(),
                        point.variable,
                        value,
                        "scheduled",
                        run_iso,
                        basis,
                    )
                )
            # v0.1.24 fix (P1-23): provider-independent physical-bounds
            # and finite check, applied to every provider immediately
            # before storage. See provider_validation.py.
            rows, rejected, dropped = provider_validation.validate_forecast_rows(rows)
            if rejected and self._diagnostics is not None:
                self._diagnostics.record(
                    source=source, event_type="validation_rejected",
                    detail=f"{rejected} value(s) outside physical bounds",
                )
            # v0.3.1 (SWF-ICS-051): recorded, not silent. Open-Meteo
            # returns today's already-elapsed hours on every poll, so a
            # steady non-zero count here is normal and a count that
            # suddenly drops to zero means the provider changed shape.
            if dropped and self._diagnostics is not None:
                self._diagnostics.record(
                    source=source, event_type="past_hours_dropped",
                    detail=f"{dropped} row(s) with valid_at <= issued_at",
                )

            await self.hass.async_add_executor_job(
                self._db.insert_forecast_snapshots_bulk, rows
            )

            # v0.1.24 fix (P0-04), CRITICAL: the fingerprint is now
            # recorded ONLY AFTER the rows are durably stored.
            #
            # It used to be set — both in the in-memory cache and in the
            # database — before insert_forecast_snapshots_bulk ran. The
            # external audit described this as a crash window, but the
            # in-memory half makes it worse than that: an ordinary insert
            # failure (a transient SQLite error, a full disk, a
            # connection closed by the P0-03 unload race) was enough. The
            # run was then treated as already-processed for the rest of
            # the process lifetime, and permanently after restart because
            # the fingerprint had also been persisted. A complete
            # provider run vanished with no error surfaced anywhere.
            #
            # Ordering alone closes it: if the insert raises, neither the
            # cache nor the database is updated, so the next cycle
            # re-attempts the same run.
            self._last_run_fingerprint[source] = parsed.run_fingerprint
            if parsed.run_fingerprint is not None:
                await self.hass.async_add_executor_job(
                    self._db.set_provider_run_fingerprint, source, parsed.run_fingerprint
                )
            results[source] = parsed

        # v0.1.24 fix (P1-01): if EVERY source failed and at least one of
        # those failures was an authentication problem, surface it as
        # ConfigEntryAuthFailed so Home Assistant actually starts its
        # reauth flow. Raised only after the loop and only when nothing
        # usable came back, which preserves the existing per-source fault
        # tolerance for the common case where just one paid-tier key is
        # bad and the free sources still work.
        if auth_failure is not None and not results:
            raise ConfigEntryAuthFailed(
                f"Open-Meteo authentication failed: {auth_failure}"
            ) from None
        return results


class SrfCoordinator(DataUpdateCoordinator):
    def __init__(
        self,
        hass: HomeAssistant,
        db: SwissWeatherDB,
        latitude: float,
        longitude: float,
        consumer_key: str,
        consumer_secret: str,
        *,
        diagnostics: Any = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name="swissweather_fusion_srf",
            update_interval=SRF_POLL_INTERVAL,
        )
        self._db = db
        self._latitude = latitude
        self._longitude = longitude
        self._diagnostics = diagnostics
        self._client = SrfClient(
            async_get_clientsession(hass),
            consumer_key,
            consumer_secret,
            diagnostics=diagnostics,
            latitude=latitude,
            longitude=longitude,
        )
        self.health = SourceHealth()

    async def _async_update_data(self) -> list[Any]:
        from .clients.srf import SrfPermanentError
        from .fingerprint import fingerprint_points

        start = time.monotonic()
        if self._diagnostics is not None:
            self._diagnostics.record(source="srf", event_type="poll_start", detail="polling")
        used_fallback = False
        try:
            # v0.1.6: an outer backstop timeout, in addition to the
            # per-request timeouts added in the client itself — belt and
            # suspenders against a hang happening somewhere other than
            # the three explicit HTTP calls (e.g. during the token cache
            # check, or a retry loop), given the whole point is to never
            # again see a coordinator silently stop updating with no
            # error recorded.
            async with asyncio.timeout(60):
                try:
                    # v0.1.18: the confirmed-working v2/forecastpoint
                    # endpoint is now the primary fetch — genuine hourly
                    # data, not just daily. Falls back to the old
                    # daily-only endpoint below if this fails for a
                    # TRANSIENT reason; better to have some data than
                    # none, and SRF's API has surprised this project
                    # enough times that a graceful fallback is worth
                    # keeping rather than removing the old code path
                    # entirely.
                    points = await self._client.async_fetch_forecastpoint(
                        latitude=self._latitude, longitude=self._longitude
                    )
                except SrfPermanentError:
                    # v0.1.23 fix (L-11): a permanent 4xx (account/plan
                    # restriction, bad request, etc.) is NOT
                    # fallback-eligible — the daily endpoint uses the
                    # same auth and the same account, so it has no
                    # reason to succeed where the primary endpoint was
                    # permanently rejected. Falling back here used to
                    # mean every single poll wasted a second request on
                    # an endpoint that structurally cannot produce a
                    # usable "temperature" measurement anyway (see
                    # clients/srf.py's fallback docstring), while hiding
                    # the real, permanent cause behind what looked like
                    # ordinary degraded-but-functioning operation.
                    # Re-raised as-is; the outer except below classifies
                    # and records it same as any other failure.
                    raise
                except Exception as primary_err:  # noqa: BLE001
                    _LOGGER.warning(
                        "SRF v2/forecastpoint fetch failed, falling back to "
                        "the daily-only endpoint: %s",
                        primary_err,
                    )
                    # v0.1.20 fix: this failure was only ever logged to
                    # HA's own log, never recorded as a diagnostics event
                    # — so a downloaded diagnostics file could show 100%
                    # of polls silently landing on the fallback endpoint
                    # with no way to see *why* without separately pulling
                    # HA's core log too. Found investigating exactly that
                    # scenario: expert_weight_srf stuck Unknown because
                    # every single poll (6/6 observed) was landing on the
                    # daily fallback, which structurally can't produce a
                    # "temperature" measurement Model A reconciles against
                    # (see clients/srf.py's _DAY_FIELD_MAP — the fallback
                    # only ever produces temperature_daily_max/min, never
                    # plain "temperature").
                    if self._diagnostics is not None:
                        self._diagnostics.record(
                            source="srf", event_type="forecastpoint_fallback",
                            detail=f"primary forecastpoint fetch failed: {primary_err}",
                        )
                    used_fallback = True
                    points = await self._client.async_fetch_forecast(
                        latitude=self._latitude, longitude=self._longitude
                    )
        except Exception as err:  # noqa: BLE001
            duration_ms = (time.monotonic() - start) * 1000
            kind = self.health.record_error(err, duration_ms=duration_ms)
            if self._diagnostics is not None:
                self._diagnostics.record(
                    source="srf", event_type="poll_failure",
                    detail=f"{kind} error: {err}",
                )
            if kind == "auth":
                # v0.1.24 fix (P1-01): this branch used to only LOG, then
                # fall through to the generic UpdateFailed below — which
                # Home Assistant's config-entry framework does not
                # recognise as an authentication problem, so no reauth
                # flow was ever offered and the integration degraded
                # silently and indefinitely on a revoked or rotated key.
                #
                # Note on the audit's stated evidence: it claimed the
                # UpdateFailed wrapper hid the HTTP status from
                # classify_exception. That is not the case —
                # health.record_error(err) above runs on the ORIGINAL
                # exception, so classification and diagnostics were
                # always correct. The only thing missing was the raise
                # Home Assistant actually reacts to.
                #
                # `from None` rather than `from err` (P1-03): the
                # original exception's str() can contain a credential,
                # and __cause__ would resurface it in any logged
                # traceback regardless of what this message says.
                _LOGGER.error(
                    "SRF authentication failed — credentials likely need "
                    "to be re-entered (reauth flow): %s",
                    err,
                )
                raise ConfigEntryAuthFailed(
                    f"SRF authentication failed ({kind} error)"
                ) from None
            elif isinstance(err, SrfPermanentError):
                _LOGGER.error(
                    "SRF request permanently rejected (HTTP %d) — not an "
                    "auth failure, but not transient either. See the error "
                    "detail for the likely account/API-plan cause: %s",
                    err.status,
                    err,
                )
            raise UpdateFailed(
                f"SRF fetch failed ({kind} error): {redact_error_text(str(err))}"
            ) from None
        duration_ms = (time.monotonic() - start) * 1000
        self.health.record_success(duration_ms=duration_ms)

        # v0.1.23 fix (L-04's practical concern): dedupe against the
        # persisted content fingerprint of the last successfully stored
        # SRF run, same mechanism as Open-Meteo (L-06) and Meteoblue
        # (L-05) — see fingerprint.py's module docstring. An unchanged
        # SRF response (e.g. two polls landing on the same underlying
        # SRF model run within the 45-minute poll interval) no longer
        # creates a duplicate set of forecast_snapshots training rows.
        run_fingerprint = fingerprint_points(points)
        previous_fingerprint = await self.hass.async_add_executor_job(
            self._db.get_provider_run_fingerprint, "srf"
        )
        is_duplicate_run = points and run_fingerprint == previous_fingerprint
        if self._diagnostics is not None:
            self._diagnostics.record(
                source="srf", event_type="poll_success",
                detail=(
                    f"{len(points)} points"
                    + (" (fallback endpoint)" if used_fallback else "")
                    + (" (duplicate run, not stored)" if is_duplicate_run else "")
                ),
                extra={
                    "point_count": len(points),
                    "used_fallback": used_fallback,
                    "duplicate_run": is_duplicate_run,
                },
            )

        if is_duplicate_run:
            return points

        now_iso = datetime.now(timezone.utc).isoformat()
        rows = [
            ("srf", now_iso, p.valid_at.isoformat(), p.variable, p.value, "scheduled")
            for p in points
        ]
        # v0.1.24 (P1-23): shared physical-bounds validation.
        rows, rejected, dropped = provider_validation.validate_forecast_rows(rows)
        if rejected and self._diagnostics is not None:
            self._diagnostics.record(
                source="srf", event_type="validation_rejected",
                detail=f"{rejected} value(s) outside physical bounds",
            )
        await self.hass.async_add_executor_job(self._db.insert_forecast_snapshots_bulk, rows)
        if points:
            await self.hass.async_add_executor_job(
                self._db.set_provider_run_fingerprint, "srf", run_fingerprint
            )
        return points


class MeteoblueCoordinator(DataUpdateCoordinator):
    """Seasonal schedule (Mar-Oct vs Nov-Feb, both 3 calls/day) plus the
    one-bonus-call-per-storm-scenario allowance from the cross-model
    trigger. Polls every few minutes just to *check* whether it's a
    scheduled slot or a bonus call is due — most checks do nothing, which
    is the intended, credit-neutral behavior (see DEVELOPER.md).
    """

    CHECK_INTERVAL = timedelta(minutes=5)

    def __init__(
        self,
        hass: HomeAssistant,
        db: SwissWeatherDB,
        latitude: float,
        longitude: float,
        api_key: str,
        *,
        diagnostics: Any = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name="swissweather_fusion_meteoblue",
            update_interval=self.CHECK_INTERVAL,
        )
        self._db = db
        self._latitude = latitude
        self._longitude = longitude
        self._diagnostics = diagnostics
        # v0.1.24 (P1-03): see OpenMeteoCoordinator.
        self._api_key = api_key
        self._client = MeteoblueClient(async_get_clientsession(hass), api_key)
        # v0.1.23 fix (L-08): these three are still constructed with
        # empty/default in-memory state here — that part is unchanged and
        # intentional (constructing them doesn't require I/O). What
        # changed is that _async_load_persisted_state_if_needed() below
        # now overlays any DB-persisted state onto them once per
        # coordinator lifetime, so a restart no longer silently resets a
        # same-day bonus-call count or forgets an already-serviced
        # scheduled slot.
        self._bonus_tracker = BonusCallTracker()
        self._last_scheduled_call_hour: Optional[datetime] = None
        # v0.1.24 fix (P1-09): tracks the last ATTEMPT, success or
        # failure, separately from the success-only marker above.
        # _last_scheduled_call_hour was only ever set on success, so a
        # failing scheduled call re-entered the call path on every
        # 5-minute poll for the rest of that hour — up to ~12 attempts,
        # each spending a real API credit against the annual ceiling.
        self._last_scheduled_attempt_at: Optional[datetime] = None
        # v0.1.24 fix (P1-06): meteoblue had per-day and per-event caps
        # but nothing bounding the annual total. Reuses the
        # AnnualCallBudget class already built for Meteonomiqs rather
        # than growing a second implementation of the same idea.
        # NOTE the positional argument. AnnualCallBudget's parameter is
        # `annual_budget`, not `max_calls_per_year` — v0.1.25 shipped with
        # the wrong keyword and took setup down with a TypeError at
        # construction time, because no test ever called this constructor.
        # See tests/test_v0_1_26_construction.py.
        self._annual_budget = AnnualCallBudget(METEOBLUE_ANNUAL_CALL_BUDGET)
        self._state_loaded_from_db = False
        self.health = SourceHealth()

    async def _async_load_persisted_state_if_needed(self) -> None:
        """v0.1.23 fix (L-08): loads bonus-tracker and last-scheduled-hour
        state from durable storage exactly once per coordinator lifetime
        (i.e. once per HA restart/reload). Previously both of these lived
        only as plain instance attributes — reset to their empty defaults
        on every restart — meaning a restart could forget same-day bonus
        usage already spent (letting the daily allowance be exceeded
        across a reload) and forget the already-serviced scheduled slot
        (risking a duplicate provider call for the same slot right after
        the reload)."""
        if self._state_loaded_from_db:
            return
        bonus_state = await self.hass.async_add_executor_job(
            self._db.get_bonus_call_tracker_state, "meteoblue"
        )
        if bonus_state is not None:
            self._bonus_tracker = BonusCallTracker.from_state(bonus_state)
        # v0.1.24 (P1-06): restore the new annual budget the same way.
        annual_state = await self.hass.async_add_executor_job(
            self._db.get_annual_call_budget_state, "meteoblue"
        )
        if annual_state is not None:
            self._annual_budget.load_state(annual_state)
        last_hour_iso = await self.hass.async_add_executor_job(
            self._db.get_last_scheduled_call_hour, "meteoblue"
        )
        if last_hour_iso is not None:
            self._last_scheduled_call_hour = datetime.fromisoformat(last_hour_iso)
        self._state_loaded_from_db = True

    def _secret_values(self) -> list[str]:
        """v0.1.24 (P1-03) — see OpenMeteoCoordinator._secret_values."""
        return [v for v in (self._api_key,) if v]

    async def _async_persist_annual_budget_state(self) -> None:
        """v0.1.24 (P1-06): persist the annual counter the same way the
        bonus tracker already is, so it survives restarts (the L-07 fix
        applied to meteoblue's new budget)."""
        state = self._annual_budget.to_state()
        await self.hass.async_add_executor_job(
            self._db.set_annual_call_budget_state,
            "meteoblue",
            state["year"],
            state["calls_used"],
        )

    async def _async_persist_bonus_tracker_state(self) -> None:
        await self.hass.async_add_executor_job(
            self._db.set_bonus_call_tracker_state, "meteoblue", self._bonus_tracker.to_state()
        )

    async def async_request_bonus_call(self) -> bool:
        """Called by the cross-model trigger (see ModelBCoordinator). Returns
        True if a bonus call was actually made, False if the daily
        allowance was already used.
        """
        await self._async_load_persisted_state_if_needed()
        today = datetime.now(timezone.utc).date()
        # v0.1.15 fix: reserves the slot atomically before the fetch, not
        # after — the original race window was specifically the await
        # below (the HTTP call), where a second concurrent trigger could
        # pass the same can_use_bonus_call check before either recorded
        # usage. This does mean a failed fetch still counts against the
        # daily allowance rather than being refunded — a deliberate,
        # simpler trade-off given how rare and already-protected (by the
        # calling coordinator's own overlap protection) this path is.
        if not self._bonus_tracker.try_use_bonus_call(today=today):
            return False
        # v0.1.23 fix (L-08): persist immediately after reserving the
        # slot, not just in memory — a restart between this point and the
        # next scheduled poll must not forget that this call already
        # counted against today's allowance.
        await self._async_persist_bonus_tracker_state()
        await self._async_fetch_and_store(trigger_reason="storm_trigger")
        return True

    async def _async_fetch_and_store(self, *, trigger_reason: str) -> None:
        start = time.monotonic()
        # v0.1.14: same defense-in-depth backstop added to every other
        # coordinator — see OpenMeteoCoordinator's comment for the reason.
        async with asyncio.timeout(60):
            parsed = await self._client.async_fetch_forecast(
                latitude=self._latitude, longitude=self._longitude
            )
        self.health.record_success(duration_ms=(time.monotonic() - start) * 1000)

        # v0.1.23 fix (L-05): meteoblue previously had NO dedup mechanism
        # at all — every scheduled or bonus poll was inserted
        # unconditionally, even if the upstream model run hadn't actually
        # changed. Same persisted-fingerprint mechanism as Open-Meteo
        # (L-06) and SRF (L-04's practical fix), see fingerprint.py.
        previous_fingerprint = await self.hass.async_add_executor_job(
            self._db.get_provider_run_fingerprint, "meteoblue"
        )
        is_duplicate_run = bool(parsed.points) and parsed.run_fingerprint == previous_fingerprint
        if self._diagnostics is not None:
            self._diagnostics.record(
                source="meteoblue", event_type="poll_success",
                detail=(
                    f"{len(parsed.points)} points ({trigger_reason})"
                    + (" (duplicate run, not stored)" if is_duplicate_run else "")
                ),
            )
        if is_duplicate_run:
            return
        rows = [
            (
                "meteoblue",
                parsed.issued_at.isoformat(),
                p.valid_at.isoformat(),
                p.variable,
                p.value,
                trigger_reason,
            )
            for p in parsed.points
        ]
        # v0.2.5 (SWF-025-002): store meteoblue's own hourly confidence
        # score. It has been parsed into
        # ParsedMeteoblueForecast.predictability since v0.1.x and thrown
        # away ever since — the architecture document's Class D
        # ("provider metadata") gap. A source telling us it is unsure
        # about a particular hour is information.
        if parsed.predictability:
            for point, confidence in zip(
                [p for p in parsed.points if p.variable == "temperature"],
                parsed.predictability,
            ):
                if confidence is None:
                    continue
                rows.append((
                    "meteoblue", parsed.issued_at.isoformat(),
                    point.valid_at.isoformat(), "predictability",
                    confidence, trigger_reason,
                ))

        # v0.1.24 fix (P1-24): surface an array-length mismatch instead
        # of letting zip() truncate silently. Open-Meteo has done this
        # since v0.1.19; meteoblue had no equivalent.
        if parsed.array_length_mismatches:
            _LOGGER.warning(
                "meteoblue: hourly array length mismatch for %s — the longer "
                "array's tail was truncated (see clients/meteoblue.py)",
                ", ".join(parsed.array_length_mismatches),
            )
            if self._diagnostics is not None:
                self._diagnostics.record(
                    source="meteoblue", event_type="parse_warning",
                    detail=(
                        "hourly array length mismatch for: "
                        + ", ".join(parsed.array_length_mismatches)
                    ),
                )

        # v0.1.24 (P1-23): shared physical-bounds validation.
        rows, rejected, dropped = provider_validation.validate_forecast_rows(rows)
        if rejected and self._diagnostics is not None:
            self._diagnostics.record(
                source="meteoblue", event_type="validation_rejected",
                detail=f"{rejected} value(s) outside physical bounds",
            )
        await self.hass.async_add_executor_job(self._db.insert_forecast_snapshots_bulk, rows)
        if parsed.points and parsed.run_fingerprint is not None:
            await self.hass.async_add_executor_job(
                self._db.set_provider_run_fingerprint, "meteoblue", parsed.run_fingerprint
            )

    async def _async_update_data(self) -> None:
        # v0.1.6 fix: this used hardcoded UTC ("local_dt" was a misnomer —
        # it wasn't local at all). In summer (CEST = UTC+2), that meant
        # meteoblue was actually polling at 14:00/18:00/22:00 local time
        # instead of the intended 12:00/16:00/20:00 — a real 2-hour
        # scheduling offset, caught from a production log showing
        # meteoblue hadn't polled yet at a time it should have. Now uses
        # HA's own configured-timezone "now" helper, the standard pattern
        # for this rather than assuming UTC equals local time.
        await self._async_load_persisted_state_if_needed()
        local_dt = dt_util.now()
        if not should_fire_scheduled_call(
            local_dt=local_dt, last_scheduled_call_hour=self._last_scheduled_call_hour
        ):
            return None
        # v0.1.24 fix (P1-09): bound retry frequency within a slot that
        # is still unserviced because the last attempt failed.
        if self._last_scheduled_attempt_at is not None:
            since_attempt = local_dt - self._last_scheduled_attempt_at
            if since_attempt < METEOBLUE_SCHEDULED_RETRY_COOLDOWN:
                return None

        # v0.1.24 fix (P1-06): reserve against the annual budget before
        # spending a credit. Deliberately a quiet skip rather than an
        # UpdateFailed — an exhausted annual budget is a designed
        # operating state, not a fault, and this matches the style of the
        # "not a scheduled slot yet" early return directly above.
        if not self._annual_budget.try_call(today=local_dt.date()):
            _LOGGER.warning(
                "meteoblue annual call budget exhausted (%s calls/year); "
                "skipping this scheduled slot",
                METEOBLUE_ANNUAL_CALL_BUDGET,
            )
            return None
        await self._async_persist_annual_budget_state()

        self._last_scheduled_attempt_at = local_dt
        try:
            await self._async_fetch_and_store(trigger_reason="scheduled")
            self._last_scheduled_call_hour = local_dt
            # v0.1.23 fix (L-08): persist the serviced slot immediately —
            # previously only held in memory, so a restart right after a
            # successful scheduled call could forget it happened and fire
            # a duplicate call for the same slot.
            await self.hass.async_add_executor_job(
                self._db.set_last_scheduled_call_hour, "meteoblue", local_dt.isoformat()
            )
        except Exception as err:  # noqa: BLE001
            kind = self.health.record_error(err)
            # v0.1.24 (P1-03): the meteoblue client also embeds its key in
            # the request URL, so raw exception text can carry it.
            safe_err = redact_secret_values(str(err), secrets=self._secret_values())
            if self._diagnostics is not None:
                self._diagnostics.record(
                    source="meteoblue", event_type="poll_failure", detail=safe_err
                )
            # v0.1.24 fix (P1-01): meteoblue had no auth branch at all.
            if kind == "auth":
                raise ConfigEntryAuthFailed(
                    "meteoblue authentication failed"
                ) from None
            raise UpdateFailed(f"meteoblue fetch failed: {safe_err}") from None
        return None


class CombiPrecipCoordinator(DataUpdateCoordinator):
    """Continuous 5-min polling — this is a Model B feature source, not a
    Model A blend expert, so results are stored in radar_observations, not
    forecast_snapshots (see storage/db.py and DEVELOPER.md).
    """

    def __init__(
        self,
        hass: HomeAssistant,
        db: SwissWeatherDB,
        latitude: float,
        longitude: float,
        *,
        diagnostics: Any = None,
    ) -> None:
        from .const import COMBIPRECIP_POLL_INTERVAL

        super().__init__(
            hass,
            _LOGGER,
            name="swissweather_fusion_combiprecip",
            update_interval=COMBIPRECIP_POLL_INTERVAL,
        )
        self._db = db
        self._diagnostics = diagnostics
        self._client = CombiPrecipClient(
            async_get_clientsession(hass),
            latitude,
            longitude,
            bearing_degrees=UPWIND_BEARING_DEGREES,
            distances_km=UPWIND_DISTANCES_KM,
            labels=UPWIND_POINT_LABELS,
        )
        self._libraries_logged = False
        self.health = SourceHealth()

    @property
    def reader_libraries(self) -> Optional[dict[str, str]]:
        """h5py and HDF5 versions the isolated radar reader reported."""
        return getattr(self._client, "reader_libraries", None)

    def _log_reader_libraries_once(self) -> None:
        """v0.4.2 (SWF-042-004): say once which HDF5 library reads radar.

        HDF5 1.14.6 and older have published memory-safety defects for
        malformed files. h5py from PyPI brings HDF5 2.0, but another
        build may be linked against a system library, and nothing else
        would show it. The reader is isolated either way, so this informs;
        it does not disable radar.
        """
        libraries = self.reader_libraries
        if self._libraries_logged or not libraries:
            return
        self._libraries_logged = True
        major = libraries["hdf5"].split(".", 1)[0]
        log = _LOGGER.warning if major in ("0", "1") else _LOGGER.info
        log(
            "Radar files are read with h5py %s and HDF5 %s%s",
            libraries["h5py"], libraries["hdf5"],
            " (HDF5 before 2.0 has known defects with malformed files; "
            "the isolated reader limits their effect)"
            if major in ("0", "1") else "",
        )

    async def _async_update_data(self) -> list[Any]:
        start = time.monotonic()
        try:
            # v0.1.7 fix: this used to do `with tempfile.TemporaryDirectory()`
            # directly here, with the actual file write happening inside
            # the awaited client call — HA's own loop-blocking detector
            # caught both the file write and the temp-dir cleanup
            # happening synchronously on the event loop. Now: async
            # download only, then the entire blocking sequence (temp dir,
            # write, h5py parse, cleanup) runs via one executor job.
            #
            # v0.1.14: outer backstop timeout, longer than most other
            # coordinators' (120s vs 60s) since this is the one client
            # downloading an actual binary file plus running an
            # executor-wrapped HDF5 parse, not just a small JSON response.
            #
            # v0.4.1 (SWF-SEC-001): the parse now runs in a separate
            # process with its own 25 s limit (clients/radar_hdf5_worker.py),
            # so a corrupt file can no longer crash or freeze Home
            # Assistant. The executor job only waits for that process.
            async with asyncio.timeout(120):
                data = await self._client.async_fetch_latest_bytes()
                values = await self.hass.async_add_executor_job(
                    self._client.extract_from_bytes, data
                )
        except Exception as err:  # noqa: BLE001
            self.health.record_error(err, duration_ms=(time.monotonic() - start) * 1000)
            if self._diagnostics is not None:
                self._diagnostics.record(
                    source="combiprecip", event_type="poll_failure", detail=str(err)
                )
            raise UpdateFailed(
                f"CombiPrecip fetch failed: {redact_error_text(str(err))}"
            ) from err
        # v0.2.2 (SWF-021-006): success is recorded only after the row is
        # durably stored — see the comment at the write below.
        # Only the "local" point goes into radar_observations (const.py
        # schema — one row per scan for the configured location); the
        # upwind points are Model B-only features and are passed straight
        # through to ModelBCoordinator rather than persisted separately,
        # since their value is in the live signal, not historical trend.
        local = next((v for v in values if v.label == "local"), None)
        if local is not None:
            # v0.2.2 fix (SWF-021-006), CRITICAL: the attribute is
            # precip_accum_mm_1h, renamed in v0.1.24 when P1-14
            # established that CombiPrecip reports a one-hour
            # ACCUMULATION rather than an instantaneous rate. This call
            # site was missed, so every radar cycle raised
            # AttributeError.
            #
            # It failed in the most misleading possible place: AFTER
            # health.record_success() and AFTER the "N points extracted"
            # diagnostics event. So telemetry reported CombiPrecip
            # healthy and succeeding while radar_observations stayed
            # empty and the coordinator's .data was never updated —
            # meaning Model B received no radar signal at all, and the
            # storm score had only its station-tendency half.
            #
            # The lesson for the ordering: success must not be recorded
            # until the work is actually complete. record_success() has
            # been moved below this write for that reason.
            await self.hass.async_add_executor_job(
                self._db.insert_radar_observation,
                local.valid_at.isoformat(),
                local.precip_accum_mm_1h,
                None,
                local.quality,
            )
        self.health.record_success(duration_ms=(time.monotonic() - start) * 1000)
        self._log_reader_libraries_once()
        if self._diagnostics is not None:
            self._diagnostics.record(
                source="combiprecip", event_type="poll_success",
                detail=f"{len(values)} points extracted",
            )
        return values


class StationCoordinator(DataUpdateCoordinator):
    """Reads the configured local sensor entities and logs them — this is
    the ground truth everything else gets corrected against.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        db: SwissWeatherDB,
        temp_entity: str,
        humidity_entity: str,
        pressure_entity: str,
        *,
        pressure_is_sea_level: bool = True,
        elevation_m: Optional[float] = None,
        diagnostics: Any = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name="swissweather_fusion_station",
            update_interval=STATION_POLL_INTERVAL,
        )
        self._db = db
        self._temp_entity = temp_entity
        self._humidity_entity = humidity_entity
        self._pressure_entity = pressure_entity
        self._diagnostics = diagnostics
        # v0.1.24 (P1-22): see _async_update_data.
        self._pressure_is_sea_level = pressure_is_sea_level
        # v0.2.3 (SWF-023-001): station-minus-provider pressure, exposed
        # as a diagnostic sensor so a datum mismatch is visible rather
        # than inferred.
        self.pressure_reference_delta: Optional[float] = None
        # v0.2.4 (SWF-024-002): station-minus-provider for every learned
        # measurement, exposed as diagnostic sensors.
        self.reference_deltas: dict[str, Optional[float]] = {
            "temperature": None, "humidity": None, "pressure": None,
        }
        self._elevation_m = elevation_m

    def _read_float_state(
        self, entity_id: str, measurement_kind: str
    ) -> Optional[float]:
        """Read one station entity, in the units the models expect.

        **v0.1.24 fix (P1-20)**: float() happily parses "nan", "inf",
        "-inf" and "Infinity" without raising, so those sailed straight
        through the old `except ValueError` into station_observations and
        from there into Model A's EMA and Model B's tendency math. A
        single non-finite sample permanently poisons an EMA bucket —
        there is no mechanism for an EMA to forget a value it has already
        absorbed. Treated the same as "unknown"/"unavailable".

        **v0.1.24 fix (P1-21)**: the reading is now converted from the
        entity's own declared unit. Previously the raw number was used
        as-is, so a Fahrenheit or inHg sensor produced numerically
        plausible but badly wrong values which Model A would faithfully
        learn as provider bias. An unrecognised unit yields None rather
        than a guess — see unit_conversion.py.
        """
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable"):
            return None
        try:
            value = float(state.state)
        except (ValueError, TypeError):
            return None
        if not math.isfinite(value):
            return None

        unit = None
        try:
            unit = state.attributes.get("unit_of_measurement")
        except AttributeError:  # pragma: no cover - defensive
            unit = None

        if measurement_kind == "temperature":
            return unit_conversion.convert_temperature_to_celsius(value, unit)
        if measurement_kind == "pressure":
            return unit_conversion.convert_pressure_to_hpa(value, unit)
        if measurement_kind == "humidity":
            return unit_conversion.convert_humidity_to_percent(value, unit)
        return value

    async def _async_update_data(self) -> dict[str, Optional[float]]:
        temperature = self._read_float_state(self._temp_entity, "temperature")
        humidity = self._read_float_state(self._humidity_entity, "humidity")
        pressure = self._read_float_state(self._pressure_entity, "pressure")

        # v0.1.24 fix (P1-22): reduce a station-level pressure reading to
        # mean sea level, so it is comparable with every provider's
        # forecast pressure (all of which are MSL — Open-Meteo's
        # pressure_msl, meteoblue's sealevelpressure). Without this,
        # Model A absorbs a constant elevation-dependent offset as
        # "bias".
        #
        # Gated on an explicit user answer rather than a heuristic
        # because it genuinely cannot be inferred: Netatmo, the reference
        # station here, publishes BOTH a sea-level-normalised "Pressure"
        # and a raw "AbsolutePressure", and Home Assistant gives both the
        # same device class. See CONF_STATION_PRESSURE_IS_SEA_LEVEL.
        raw_pressure = pressure
        if pressure is not None and not self._pressure_is_sea_level:
            pressure = unit_conversion.reduce_station_pressure_to_sea_level(
                pressure, self._elevation_m, temperature
            )

        # v0.2.1 fix (SWF-P1-009): sanity-check the result, because the
        # setting that drives it is invisible in its consequences.
        #
        # A real installation configured Netatmo's normalised "Pressure"
        # entity while telling the integration it reported station-level
        # pressure. The reading was therefore reduced to sea level a
        # SECOND time: 1024.2 hPa became 1089.8, a fabricated +65.6 hPa.
        # Model A then dutifully learned that as a -66.8 hPa forecast
        # bias and began dragging the blended pressure upward. Nothing
        # complained, because every individual step was working exactly
        # as designed.
        #
        # The situation is self-diagnosing and nothing was looking: the
        # station's own value disagreed with every provider's MSL
        # forecast by 66 hPa. A checkbox whose consequences are invisible
        # needs a check with visible consequences.
        if pressure is not None and not (
            PRESSURE_PLAUSIBLE_MIN_HPA <= pressure <= PRESSURE_PLAUSIBLE_MAX_HPA
        ):
            _LOGGER.warning(
                "Station pressure of %.1f hPa is outside the plausible range "
                "%.0f-%.0f hPa after processing (raw reading %.1f hPa, "
                "sea-level setting: %s). The most likely cause is that the "
                "'pressure sensor already reports sea-level pressure' option "
                "is set incorrectly — check it under Configure. Discarding "
                "this reading rather than letting Model A learn from it.",
                pressure,
                PRESSURE_PLAUSIBLE_MIN_HPA,
                PRESSURE_PLAUSIBLE_MAX_HPA,
                raw_pressure if raw_pressure is not None else float("nan"),
                "on" if self._pressure_is_sea_level else "off",
            )
            if self._diagnostics is not None:
                self._diagnostics.record(
                    source="station", event_type="data_quality",
                    detail=(
                        f"implausible pressure {pressure:.1f} hPa discarded; "
                        "check the sea-level pressure setting"
                    ),
                )
            # Discarded, not stored. A single implausible sample
            # permanently distorts an EMA bucket, and there is no
            # mechanism for an EMA to forget one.
            pressure = None

        # v0.2.3 / v0.2.4 (SWF-023-001, SWF-024-002): cross-check every
        # station measurement against the provider consensus.
        #
        # The absolute-bounds check above only catches an error when the
        # resulting number happens to be impossible. A double-reduced
        # 1024 hPa reading exceeds a world record and is caught; the
        # identical error on a 1010 hPa day lands at 1075 and is not.
        # That is luck, not detection.
        #
        # v0.2.3 fixed this for pressure only, because pressure was the
        # measurement that happened to break first. Temperature and
        # humidity are learned from the same single station with the same
        # total trust: a sensor in afternoon sun reads several degrees
        # high, and Model A would conclude all five providers forecast
        # cold and warm the blend to match a badly-sited thermometer.
        #
        # The tolerances are deliberately wide — see
        # STATION_REFERENCE_TOLERANCES. They reject gross configuration
        # errors, not microclimate, because genuine local difference is
        # exactly the signal this project exists to learn. The deltas are
        # recorded either way, so slow drift stays visible on a sensor
        # even when it is not rejected.
        hour_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H")
        checked = {
            "temperature": temperature,
            "humidity": humidity,
            "pressure": pressure,
        }
        for variable, value in checked.items():
            self.reference_deltas[variable] = None
            if value is None:
                continue
            reference = await self.hass.async_add_executor_job(
                self._db.get_reference_value, variable, hour_prefix
            )
            if reference is None:
                continue
            delta = value - reference
            self.reference_deltas[variable] = round(delta, 1)
            tolerance = STATION_REFERENCE_TOLERANCES.get(variable)
            if tolerance is None or abs(delta) <= tolerance:
                continue

            _LOGGER.warning(
                "Station %s of %.1f disagrees with the provider consensus "
                "%.1f by %+.1f, beyond the %.0f tolerance. That is far "
                "outside any legitimate local difference and usually means "
                "the sensor is misconfigured (wrong unit, wrong entity, or "
                "for pressure the sea-level option set incorrectly). "
                "Discarding this reading rather than letting Model A learn "
                "from it.",
                variable, value, reference, delta, tolerance,
            )
            if self._diagnostics is not None:
                self._diagnostics.record(
                    source="station", event_type="data_quality",
                    detail=(
                        f"{variable} {value:.1f} disagrees with provider "
                        f"consensus {reference:.1f} by {delta:+.1f}"
                    ),
                )
            if variable == "temperature":
                temperature = None
            elif variable == "humidity":
                humidity = None
            else:
                pressure = None

        # Retained for the pressure-specific diagnostic sensor.
        self.pressure_reference_delta = self.reference_deltas.get("pressure")

        # v0.1.24 fix (IND-02): do not write a row when every value is
        # missing. compute_tendency_features used to take samples[-1]
        # wholesale, so one all-None row at the end of the window blanked
        # all nine tendency features and dropped the storm score to zero
        # despite an hour of good data sitting behind it. model_b.py now
        # resolves its endpoints per measurement, which is the real fix;
        # not writing empty rows in the first place keeps the table
        # honest and reduces volume against the retention window.
        if temperature is None and humidity is None and pressure is None:
            return {"temperature": None, "humidity": None, "pressure": None}

        now_iso = datetime.now(timezone.utc).isoformat()
        # v0.1.14: same defense-in-depth backstop as every other
        # coordinator now has.
        #
        # v0.3.6: shielded. The readings come from Home Assistant's own
        # sensors, not from the database, so a slow write is no reason to
        # make the station entities unavailable. The write still
        # completes — a timeout never cancelled the executor thread
        # anyway — and the slow write is logged instead of failing the
        # cycle.
        write = asyncio.ensure_future(
            self.hass.async_add_executor_job(
                self._db.insert_station_observation, now_iso, temperature, humidity, pressure
            )
        )
        write.add_done_callback(_log_late_failure)
        try:
            async with asyncio.timeout(30):
                await asyncio.shield(write)
        except TimeoutError:
            _LOGGER.warning(
                "Station observation write took over 30 s; it completes in "
                "the background"
            )
        return {"temperature": temperature, "humidity": humidity, "pressure": pressure}


class MeteonomiqsCoordinator(DataUpdateCoordinator):
    """Daily keep-alive (unconditional, prevents the ~30-day inactivity
    revocation) plus event-triggered bonus calls from the cross-model
    trigger. See DEVELOPER.md ("Why Meteonomiqs needs a daily heartbeat").

    During Mar-Oct (the same storm-season window as meteoblue's schedule),
    the daily keep-alive call uses /forecast/hourly (pressure,
    precipitation) at local noon instead of /nowcast — this is NOT
    an additional call, either satisfies the same keep-alive requirement,
    so the annual budget is unaffected; it's just a more useful payload on
    the day it's needed. Outside that window, or if noon has already
    passed without a call happening yet that day, the plain nowcast
    keep-alive is used as the fallback — the priority is never missing a
    day, not always hitting noon exactly.
    """

    # v0.1.28 fix (SWF-P2-006): 1 hour, not 6.
    #
    # const.py states this call happens "at local noon", and the hour was
    # chosen for a meteorological reason — the seasonal /forecast/hourly
    # upgrade is most useful then. But noon was only ever a GATE
    # (`local_now.hour >= 12`), not a schedule, and the coordinator woke
    # every 6 hours counted from Home Assistant start-up. The real call
    # time was therefore "the first check after noon", anywhere from
    # 12:00 to nearly 18:00, silently drifting on every restart. An
    # installation started at 08:14 made its daily call at 14:14.
    #
    # An hourly check makes the call land within an hour of noon, always.
    # It costs nothing: the daily gate (_last_successful_call_date) and
    # the noon gate both still apply, so 23 of the 24 checks return
    # immediately without touching the network, and — since v0.1.27's
    # SWF-P1-001 fix — without reserving quota either.
    CHECK_INTERVAL = timedelta(hours=1)

    def __init__(
        self,
        hass: HomeAssistant,
        db: SwissWeatherDB,
        latitude: float,
        longitude: float,
        api_key: str,
        *,
        diagnostics: Any = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name="swissweather_fusion_meteonomiqs",
            update_interval=self.CHECK_INTERVAL,
        )
        self._db = db
        self._latitude = latitude
        self._longitude = longitude
        self._diagnostics = diagnostics
        self._client = MeteonomiqsClient(async_get_clientsession(hass), api_key)
        self._budget = AnnualCallBudget(METEONOMIQS_ANNUAL_CALL_BUDGET)
        # v0.1.17 fix: previously had no per-day cap on bonus calls at
        # all — see async_request_bonus_call and const.py's
        # METEONOMIQS_MAX_BONUS_CALLS_PER_EVENT for the full story.
        self._bonus_tracker = BonusCallTracker(
            max_calls_per_day=METEONOMIQS_MAX_BONUS_CALLS_PER_EVENT
        )
        self._last_successful_call_date: Optional[date] = None
        self.last_nowcast: Optional[Any] = None
        self.last_hourly_forecast: Optional[list[Any]] = None
        # v0.1.23 fix (L-07, and the same L-08 bug class applied here
        # too): _budget and _bonus_tracker above are both still
        # constructed with empty in-memory state — that part is
        # unchanged. _async_load_persisted_state_if_needed() below
        # overlays DB-persisted state onto them once per coordinator
        # lifetime, so a restart no longer resets the annual call counter
        # (L-07) or the same-day bonus-call allowance (L-08's bug class,
        # previously only fixed for meteoblue's own tracker).
        self._state_loaded_from_db = False
        self.health = SourceHealth()

    async def _async_load_persisted_state_if_needed(self) -> None:
        if self._state_loaded_from_db:
            return
        budget_state = await self.hass.async_add_executor_job(
            self._db.get_annual_call_budget_state, "meteonomiqs"
        )
        if budget_state is not None:
            self._budget.load_state(budget_state)
        bonus_state = await self.hass.async_add_executor_job(
            self._db.get_bonus_call_tracker_state, "meteonomiqs"
        )
        if bonus_state is not None:
            self._bonus_tracker = BonusCallTracker.from_state(
                bonus_state, max_calls_per_day=METEONOMIQS_MAX_BONUS_CALLS_PER_EVENT
            )
        # v0.1.24 fix (P1-08): restore the daily-call marker too. Every
        # other piece of this coordinator's restart state was already
        # persisted by the L-07/L-08 fixes; this one was missed, so a
        # same-day restart forgot that today had been serviced and spent
        # an extra call.
        last_call_iso = await self.hass.async_add_executor_job(
            self._db.get_meteonomiqs_last_successful_call_date
        )
        if last_call_iso:
            try:
                self._last_successful_call_date = date.fromisoformat(last_call_iso)
            except ValueError:
                # Same philosophy as P2-02's _safe_parse_meta: a corrupt
                # value must not stop this coordinator from starting.
                _LOGGER.warning(
                    "Ignoring unparseable persisted Meteonomiqs call date %r",
                    last_call_iso,
                )
        self._state_loaded_from_db = True

    async def _async_persist_budget_and_bonus_state(self) -> None:
        """Called after every successful call that mutates either
        tracker, so the persisted state never lags behind what's actually
        been spent — the whole point of L-07/L-08 is that these numbers
        must survive a restart happening at ANY point, not just at a
        convenient checkpoint."""
        state = self._budget.to_state()
        await self.hass.async_add_executor_job(
            self._db.set_annual_call_budget_state,
            "meteonomiqs",
            state["year"],
            state["calls_used"],
        )
        await self.hass.async_add_executor_job(
            self._db.set_bonus_call_tracker_state, "meteonomiqs", self._bonus_tracker.to_state()
        )

    async def _async_persist_last_successful_call_date(self, day: date) -> None:
        """v0.1.24 fix (P1-08): persist the daily-call marker.

        This was memory-only, so it reset to None on every restart and
        the daily gate then failed to recognise a day that had already
        been serviced — firing an unnecessary extra call against a
        1000-calls/year budget after any same-day restart. During setup
        or troubleshooting that can easily be several restarts in one
        afternoon.
        """
        await self.hass.async_add_executor_job(
            self._db.set_meteonomiqs_last_successful_call_date, day.isoformat()
        )

    async def async_request_bonus_call(self) -> bool:
        """Cross-model trigger bonus call — always nowcast (the fast,
        radar-based signal), regardless of season, since this is about an
        immediate storm check, not the daily outlook the noon call gives.
        """
        await self._async_load_persisted_state_if_needed()
        today = datetime.now(timezone.utc).date()
        # v0.1.17 fix: this used to only check the overall annual budget
        # (self._budget.can_call), with no per-day cap at all — confirmed
        # in production allowing it to fire every 5 minutes (whatever the
        # underlying reason the trigger kept re-evaluating true), unlike
        # meteoblue's equivalent path which was always protected by
        # BonusCallTracker. This check is deliberately placed FIRST and
        # short-circuits before the annual-budget check — a repeatedly
        # firing trigger should be stopped by the daily cap long before
        # it's even a question of remaining annual budget.
        if not self._bonus_tracker.can_use_bonus_call(today=today):
            return False
        # v0.1.24 fix (P1-07): this used to be a plain can_call()
        # pre-filter, with the matching record_call() happening inside
        # _async_fetch_nowcast AFTER an awaited HTTP call. Two paths share
        # this same self._budget object — this bonus path and the
        # independent daily keepalive path — so both could pass the check
        # before either committed, and the real annual quota could be
        # exceeded.
        #
        # The v0.1.15 comment that used to sit here argued try_call()
        # would double-count, because the fetch recorded the call
        # itself. That was true then; the fix is to move the accounting
        # rather than keep the race. Reservation now happens exactly once,
        # synchronously, at the caller, and record_call() has been removed
        # from both fetch methods.
        if not self._budget.try_call(today=today):
            _LOGGER.warning(
                "Meteonomiqs annual budget exhausted; skipping bonus call"
            )
            return False
        self._bonus_tracker.record_bonus_call_used(today=today)
        await self._async_persist_budget_and_bonus_state()
        await self._async_fetch_nowcast(today=today)
        return True

    async def _async_fetch_nowcast(self, *, today: date) -> None:
        start = time.monotonic()
        try:
            # v0.1.14: same defense-in-depth backstop as every other
            # coordinator now has.
            async with asyncio.timeout(60):
                self.last_nowcast = await self._client.async_fetch_nowcast(
                    latitude=self._latitude, longitude=self._longitude
                )
        except Exception as err:  # noqa: BLE001
            self.health.record_error(err, duration_ms=(time.monotonic() - start) * 1000)
            if self._diagnostics is not None:
                self._diagnostics.record(
                    source="meteonomiqs", event_type="poll_failure",
                    detail=f"nowcast: {err}",
                )
            raise
        self.health.record_success(duration_ms=(time.monotonic() - start) * 1000)
        if self._diagnostics is not None:
            self._diagnostics.record(
                source="meteonomiqs", event_type="poll_success", detail="nowcast",
            )
        # v0.1.24 (P1-07): budget reservation now happens exactly once at
        # the caller, synchronously, before this awaited fetch — not here
        # afterwards. See async_request_bonus_call and _async_update_data.
        self._last_successful_call_date = today
        await self._async_persist_last_successful_call_date(today)
        await self._async_persist_budget_and_bonus_state()

    async def _async_fetch_hourly_forecast(self, *, today: date) -> None:
        start = time.monotonic()
        try:
            async with asyncio.timeout(60):
                self.last_hourly_forecast = await self._client.async_fetch_hourly_forecast(
                    latitude=self._latitude, longitude=self._longitude
                )
        except Exception as err:  # noqa: BLE001
            self.health.record_error(err, duration_ms=(time.monotonic() - start) * 1000)
            if self._diagnostics is not None:
                self._diagnostics.record(
                    source="meteonomiqs", event_type="poll_failure",
                    detail=f"hourly_forecast: {err}",
                )
            raise
        self.health.record_success(duration_ms=(time.monotonic() - start) * 1000)
        if self._diagnostics is not None:
            self._diagnostics.record(
                source="meteonomiqs", event_type="poll_success", detail="hourly_forecast",
            )
        # v0.1.24 (P1-07): see _async_fetch_nowcast.
        self._last_successful_call_date = today
        await self._async_persist_last_successful_call_date(today)
        await self._async_persist_budget_and_bonus_state()

        # v0.1.23 fix (own-review finding — "Meteonomiqs hourly forecast
        # fetched but never used"): previously self.last_hourly_forecast
        # above was the only place this data ever went — nothing read it
        # again, despite this call spending real annual-budget quota. Now
        # persisted into forecast_snapshots under variable names prefixed
        # with METEONOMIQS_HOURLY_VARIABLE_PREFIX (see const.py's comment
        # there for why the prefix matters: Meteonomiqs stays deliberately
        # excluded from ALL_FORECAST_SOURCES, so these rows can never be
        # picked up by Model A's blend, even by accident — this only makes
        # the data durable and available for future use, it does not
        # change any current scoring behavior).
        if self.last_hourly_forecast:
            now_iso = datetime.now(timezone.utc).isoformat()
            # HourlyForecastPoint is wide-format (one row per hour with
            # three named fields), unlike the narrow variable/value shape
            # every other client's forecast point uses — unpacked into
            # three narrow forecast_snapshots rows per hour here.
            rows = []
            for point in self.last_hourly_forecast:
                for suffix, value in (
                    ("pressure", point.mean_sea_level_pressure),
                    ("precip_sum", point.precipitation_sum_mm),
                    ("precip_probability", point.precipitation_probability),
                ):
                    rows.append(
                        (
                            "meteonomiqs",
                            now_iso,
                            point.valid_at.isoformat(),
                            f"{METEONOMIQS_HOURLY_VARIABLE_PREFIX}{suffix}",
                            value,
                            "scheduled",
                        )
                    )
            # v0.3.1 (SWF-ICS-014): the shared barrier, which this write
            # path bypassed entirely.
            #
            # These rows carry METEONOMIQS_HOURLY_VARIABLE_PREFIX, so they
            # are invisible to Model A's blend, to reconciliation's
            # measurement filter and to the station reference median — the
            # prefix isolation is real and was verified, so this was never
            # a learning-contamination path.
            #
            # It ran the barrier anyway, for two reasons. Unvalidated
            # rows accumulate permanently: they are never reconciled, so
            # they stay 'pending' forever, and the retention purge
            # deliberately protects pending rows. And the isolation is a
            # naming convention — one future caller dropping the prefix
            # would silently turn a bypassed write into a learned one.
            # Validating at every writer means that mistake stays cheap.
            rows, rejected, dropped = provider_validation.validate_forecast_rows(rows)
            if (rejected or dropped) and self._diagnostics is not None:
                self._diagnostics.record(
                    source="meteonomiqs", event_type="validation_rejected",
                    detail=(
                        f"{rejected} out-of-bounds value(s), "
                        f"{dropped} past-hour row(s)"
                    ),
                )
            await self.hass.async_add_executor_job(
                self._db.insert_forecast_snapshots_bulk, rows
            )

    async def _async_update_data(self) -> None:
        await self._async_load_persisted_state_if_needed()
        # v0.1.15 fix: "local_now" used to be datetime.now(timezone.utc) —
        # the same class of bug already fixed for meteoblue in v0.1.6, but
        # never checked here too, caught by an outside code review. In
        # Switzerland (CEST = UTC+2) this shifted the noon cutoff by 2
        # hours. Now uses HA's own configured-timezone helper, matching
        # the meteoblue fix.
        local_now = dt_util.now()
        today = local_now.date()

        # v0.1.15 fix: this used to be gated behind needs_keepalive_call()
        # (only True once ~30 days had passed since the last successful
        # call) wrapping the entire method below — meaning the "daily"
        # seasonal forecast call this project's own design docs describe
        # never actually fired more than once every 30 days, contradicting
        # the documented intent. Confirmed by an outside code review
        # against this exact code. The daily-once-per-day check below is
        # now the actual gate; the 30-day threshold is only a loud warning
        # if the daily logic somehow hasn't produced a successful call in
        # that long — a real problem worth surfacing, not something that
        # should have been gating every attempt in the first place.
        if needs_keepalive_call(
            last_successful_call_date=self._last_successful_call_date,
            today=today,
            max_days_between_calls=METEONOMIQS_KEEPALIVE_MAX_DAYS_BETWEEN_CALLS,
        ):
            _LOGGER.warning(
                "Meteonomiqs hasn't had a successful call in %s+ days — "
                "the daily keepalive logic may not be working, and the "
                "API key risks revocation from inactivity.",
                METEONOMIQS_KEEPALIVE_MAX_DAYS_BETWEEN_CALLS,
            )

        if self._last_successful_call_date == today:
            return None

        in_forecast_season = local_now.month in METEONOMIQS_FORECAST_SEASON_MONTHS
        past_noon = local_now.hour >= METEONOMIQS_FORECAST_CALL_HOUR_LOCAL

        # v0.1.24 fix (P1-07): the scheduled/keepalive path reserves its
        # own call, since record_call() no longer happens inside the fetch
        # methods. Deliberately record_call() and NOT try_call():
        # AnnualCallBudget's own class docstring states the keepalive must
        # never be skipped just because bonus calls consumed the budget
        # elsewhere — losing API access to inactivity-revocation is worse
        # than a slightly tighter annual count.
        #
        # The external ICS audit challenged that policy as an unbounded
        # bypass of a hard quota, which is a fair question, so the
        # arithmetic is stated here rather than left implicit: the
        # keepalive fires at most once per day (gated by
        # _last_successful_call_date above) and the bonus path at most
        # once per day (BonusCallTracker). Worst case is therefore
        # 365 + 365 = 730 calls/year against a 1000/year budget. The
        # unconditional keepalive cannot exhaust the quota; it can only
        # make the count slightly tighter, which is the trade the
        # docstring describes.
        #
        # v0.1.27 fix (SWF-P1-001): the reservation now happens INSIDE
        # each branch that actually performs a request.
        #
        # It used to run before this if/elif, which meant the seasonal
        # pre-noon case — in forecast season, checked before
        # METEONOMIQS_FORECAST_CALL_HOUR_LOCAL — incremented the annual
        # counter and then deliberately made no call at all. With a
        # 6-hourly check that is up to two phantom credits per seasonal
        # day before the real noon call, roughly tripling the recorded
        # cost of a once-daily service. Persisted quota state then
        # diverges from actual provider traffic, and the budget exhausts
        # early, taking legitimate storm-triggered bonus calls with it.
        #
        # Still recorded synchronously, before the awaited fetch, so the
        # P1-07 TOCTOU fix is preserved intact.
        try:
            if in_forecast_season and past_noon:
                self._budget.record_call(today=today)
                await self._async_fetch_hourly_forecast(today=today)
            elif not in_forecast_season:
                # Nov-Feb: nowcast is a pure keepalive with no time-of-day
                # data-quality reason to wait, unlike the seasonal forecast
                # call above — fire as soon as a new day starts.
                self._budget.record_call(today=today)
                await self._async_fetch_nowcast(today=today)
            # else: in forecast season but before local noon today — this
            # coordinator checks every 6h and may run before noon; simply
            # wait for a later check today (guaranteed within the same day,
            # since a 6h interval always has at least one check past noon).
            # NOTHING is reserved on this path: no request is made.
        except Exception as err:  # noqa: BLE001
            # A failed keep-alive is worth logging loudly — losing API
            # access entirely from inactivity is worse than a routine
            # data-fetch error elsewhere in this system. Deliberately not
            # re-raised: the next scheduled check today (or tomorrow) will
            # retry via the same daily-gate logic above.
            #
            # v0.1.24 fix (P1-01): with ONE exception. This block used to
            # swallow every failure kind, including a revoked key — so
            # the single condition this coordinator exists to prevent
            # produced no user-visible signal whatsoever. Authentication
            # failures are now re-raised as ConfigEntryAuthFailed so Home
            # Assistant starts its reauth flow; every other kind still
            # degrades silently, exactly as designed.
            #
            # classify_exception() is called directly rather than
            # health.record_error(), which already ran earlier in this
            # same call chain inside the fetch methods — calling it again
            # here would double-count the failure in diagnostics.
            _LOGGER.error(
                "Meteonomiqs keep-alive call failed: %s", redact_error_text(str(err))
            )
            if classify_exception(err) == "auth":
                raise ConfigEntryAuthFailed(
                    "Meteonomiqs authentication failed"
                ) from None
        return None


class ModelABlendCoordinator(DataUpdateCoordinator):
    """Computes Model A's blended values — both "now" and a genuine
    multi-hour forecast — in one batched executor job per refresh cycle.

    **v0.1.5 fix**: this replaces logic that used to live directly in
    weather.py's entity properties, which queried the database
    synchronously on the event loop — every other part of this project
    routes DB access through an executor job except that one. Moving the
    computation here, run once per refresh rather than once per property
    read, fixes that and is also what makes a real hourly forecast
    practical: computing 48 hours × 5 measurements as 240 individual
    blocking property-reads would have been much worse than the same
    work batched into one executor job.

    **v0.1.13 fix**: moving the work into one executor job wasn't enough
    on its own — the job itself was still doing up to ~8,400 individual
    sequential database round trips every single cycle (168 hours × 5
    measurements × up to 5 sources, each needing its own
    get_forecast_values_for_valid_at *and* get_bucket_stats call). Found
    while investigating a reported multi-hour freeze affecting every
    coordinator simultaneously — whether or not this was the full
    explanation, an executor job potentially taking a very long time
    every 10 minutes is a real problem on its own, tying up a thread far
    longer than it needs to. Now: two bulk queries
    (get_forecast_snapshots_in_window, get_all_bucket_stats) fetch
    everything needed for the whole 168-hour computation up front, and
    _blend_at becomes a pure in-memory lookup with no database access at
    all — the same math, just no longer paying for a round trip per
    individual lookup.

    Also the home of wind_speed exposure, which was already flowing
    through Model A's blend (every client already reports it) but was
    never actually surfaced on the weather entity — data that existed
    with nothing reading it.
    """

    # v0.2.0: split by parameter class (architecture doc §6).
    #
    # LEARNED_MEASUREMENTS keep the EMA bias-correction path unchanged —
    # they are the three the local station can reconcile against.
    #
    # FUSED_MEASUREMENTS are Class B: the provider states a value but this
    # installation has no ground truth for it, so a learned "bias" would
    # be fabricated. They are combined with per-parameter strategies from
    # forecast_parameters.PARAMETERS (median for precipitation-like
    # quantities, max for gusts, circular mean for bearing) rather than
    # the arithmetic mean the architecture document originally proposed —
    # see that module's docstring for why a mean is wrong here.
    LEARNED_MEASUREMENTS = ("temperature", "humidity", "pressure")
    FUSED_MEASUREMENTS = (
        "precip", "rain", "showers", "snowfall", "snow_depth",
        "precip_probability", "wind_speed", "wind_gust_speed",
        "wind_bearing", "dew_point", "apparent_temperature",
        "cloud_coverage", "visibility",
        # v0.3.4: cloud cover by layer, for downstream consumers.
        "cloud_coverage_low", "cloud_coverage_mid", "cloud_coverage_high",
        # v0.2.2 fix (SWF-021-010 / SWF-021-011): uv_index and
        # sunshine_duration were registered, requested, mapped and
        # published on the entity — but omitted from this tuple, which is
        # what the blend actually queries from storage. So both were
        # collected, stored, and then never fused or exposed. A user
        # looking for UV in the card found nothing.
        "uv_index", "sunshine_duration",
        # v0.2.5 (SWF-025-001): convective and vertical structure.
        "cape", "convective_inhibition", "freezing_level_height",
        "snowfall_height", "cloud_base",
        # v0.2.5 (SWF-025-002): provider-reported confidence, Class D.
        "predictability",
    )
    CATEGORICAL_MEASUREMENTS = ("weather_code",)
    # v0.3.3: solar radiation. Deliberately NOT part of MEASUREMENTS: it
    # does not belong in Home Assistant's weather Forecast contract, and
    # its averages are labelled at the END of their hour, unlike every
    # other parameter here. It gets its own output, "solar", built by
    # _compute_solar_forecast with explicit period semantics.
    RADIATION_MEASUREMENTS = tuple(
        name for triple in RADIATION_TRIPLES for name in triple
    )
    # Everything queried from storage in one pass.
    MEASUREMENTS = LEARNED_MEASUREMENTS + FUSED_MEASUREMENTS + CATEGORICAL_MEASUREMENTS
    # 7 days rather than 2 — needed for meaningful daily/twice-daily
    # coverage (added alongside precipitation-in-mm for those views), and
    # matches roughly CH2/meteoblue's own horizons. Sources with shorter
    # horizons (CH1's ~33-45h) simply taper off within this window rather
    # than every hour having full coverage from every source.
    FORECAST_HOURS_AHEAD = 168

    def __init__(self, hass: HomeAssistant, db: SwissWeatherDB) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name="swissweather_fusion_blend",
            update_interval=timedelta(minutes=10),
        )
        self._db = db
        # v0.3.6: see _SingleFlight and _async_update_data.
        self._flight = _SingleFlight("blend")
        self._last_success_monotonic: Optional[float] = None

    def _is_daytime_at(self, when: datetime) -> Optional[bool]:
        """Whether the sun is above the horizon at `when` (v0.1.28).

        Uses Home Assistant's own astral helpers so the answer matches
        core's sun entity and the installation's real location. Returns
        None if that cannot be determined, which makes derive_condition
        fall back to its pre-v0.1.28 behaviour rather than guessing.
        """
        try:
            from homeassistant.helpers.sun import get_astral_event_date

            from homeassistant.util import dt as dt_util

            local = dt_util.as_local(when)
            sunrise = get_astral_event_date(self.hass, "sunrise", local.date())
            sunset = get_astral_event_date(self.hass, "sunset", local.date())
            if sunrise is None or sunset is None:
                return None
            return sunrise <= when < sunset
        except Exception:  # noqa: BLE001 - a forecast icon must never break a refresh
            return None

    async def _async_update_data(self) -> dict[str, Any]:
        # v0.1.14: same defense-in-depth backstop as every other
        # coordinator now has. Generous (120s) since this job now does
        # two bulk queries plus in-memory processing of a potentially
        # large result set (v0.1.13's fix), still bounded but with
        # headroom.
        #
        # v0.3.6: a slow cycle no longer makes the weather entity
        # unavailable. While a computation is still running — or after it
        # has exceeded the timeout and is still finishing — the previous
        # blend is served, as long as it is younger than
        # BLEND_MAX_STALE_SECONDS. Only once the last good blend is older
        # than that does the coordinator fail, because by then the first
        # forecast hours shown would be misleading.
        if self._flight.busy:
            return self._serve_previous("previous computation still running")
        future = self._flight.start(
            self.hass.async_add_executor_job(self._compute_blend)
        )
        try:
            result = await self._flight.wait(future, 120)
        except TimeoutError:
            return self._serve_previous("computation exceeded 120 s")
        self._last_success_monotonic = time.monotonic()
        return result

    # v0.3.6: how old the last good blend may be and still be served when
    # a cycle cannot produce a new one. Two hours: twelve missed cycles,
    # and still within the hour-by-hour resolution the entity exposes.
    BLEND_MAX_STALE_SECONDS = 2 * 3600

    def _serve_previous(self, reason: str) -> dict[str, Any]:
        age = (
            None
            if self._last_success_monotonic is None
            else time.monotonic() - self._last_success_monotonic
        )
        if self.data is None or age is None or age > self.BLEND_MAX_STALE_SECONDS:
            raise UpdateFailed(f"Blend unavailable: {reason}")
        _LOGGER.warning(
            "Blend cycle skipped (%s); serving the blend computed %d s ago",
            reason, int(age),
        )
        return self.data

    # -- v0.4.0: error persistence (C3) and derived dew point (C4) --------

    def _persistence_state(self, now: datetime) -> dict[str, tuple[float, dict[int, float]]]:
        """Latest observed 1-hour error and fitted phi per measurement.

        `now` is the blend's issue hour. The error is the station reading
        nearest that hour (within the reconciliation tolerance, never from
        the future) minus the learned 1-hour forecast recorded for it in
        blend_comparison; if that hour has no such forecast yet, the hour
        before. The phis are refitted once per issue hour from the last
        PERSISTENCE_WINDOW_DAYS of reconciled comparisons — the same
        construction the replay on a real installation validated
        (release audit v0.4.0 §3).

        Never raises into the blend: any failure means no shift.
        """
        from .models import model_a

        try:
            if getattr(self, "_persistence_fit_hour", None) != now:
                self._persistence_phis = self._fit_persistence(now)
                self._persistence_fit_hour = now
            phis = self._persistence_phis
            if not phis:
                return {}
            hours = [now, now - timedelta(hours=1)]
            learned = self._db.get_lead1_learned_values(h.isoformat() for h in hours)
            tolerance = timedelta(minutes=model_a.RECONCILIATION_TOLERANCE_MINUTES)
            real_now = model_a.utcnow()
            obs_rows = self._db.get_station_observations_between(
                (hours[-1] - tolerance).isoformat(), real_now.isoformat()
            )
            candidates: dict[str, list[tuple[datetime, Any]]] = {
                m: [] for m in self.LEARNED_MEASUREMENTS
            }
            for row in obs_rows:
                ts = datetime.fromisoformat(row["ts"])
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                if ts > real_now:
                    continue
                for m in self.LEARNED_MEASUREMENTS:
                    candidates[m].append((ts, row[m]))
            state: dict[str, tuple[float, dict[int, float]]] = {}
            for m in self.LEARNED_MEASUREMENTS:
                fitted = phis.get(m)
                if not fitted:
                    continue
                for hour in hours:
                    forecast = learned.get((m, hour.isoformat()))
                    if forecast is None:
                        continue
                    observed = model_a.find_nearest_observation(
                        target=hour, candidates=candidates[m]
                    )
                    if observed is None:
                        continue
                    state[m] = (observed - forecast, fitted)
                    break
            return state
        except Exception:  # noqa: BLE001
            _LOGGER.warning(
                "Error persistence unavailable this cycle; forecast published "
                "without it", exc_info=True,
            )
            return {}

    def _fit_persistence(self, now: datetime) -> dict[str, dict[int, float]]:
        """phi per measurement and fitted lead, from reconciled history."""
        from .models import model_a

        since = (now - timedelta(days=PERSISTENCE_WINDOW_DAYS)).isoformat()
        rows = self._db.get_persistence_history(
            since_valid_at=since, leads=PERSISTENCE_FIT_LEADS
        )
        error_1h: dict[tuple[str, datetime], float] = {}
        for r in rows:
            if r["lead_hours"] == 1:
                error_1h[(r["measurement"], datetime.fromisoformat(r["valid_at"]))] = (
                    r["actual_value"] - r["learned_value"]
                )
        pairs: dict[tuple[str, int], list[tuple[float, float]]] = {}
        for r in rows:
            lead = r["lead_hours"]
            if lead not in PERSISTENCE_FIT_LEADS:
                continue
            issue_hour = datetime.fromisoformat(r["issued_at"]).replace(
                minute=0, second=0, microsecond=0
            )
            m = r["measurement"]
            predictor = error_1h.get((m, issue_hour))
            if predictor is None:
                predictor = error_1h.get((m, issue_hour - timedelta(hours=1)))
            if predictor is None:
                continue
            pairs.setdefault((m, lead), []).append(
                (r["actual_value"] - r["learned_value"], predictor)
            )
        fitted: dict[str, dict[int, float]] = {}
        for (m, lead), lst in pairs.items():
            phi = model_a.fit_persistence_phi(lst)
            if phi is not None:
                fitted.setdefault(m, {})[lead] = phi
        return fitted

    @staticmethod
    def _persistence_delta(measurement: str, lead: int, persistence: dict) -> float:
        from .models import model_a

        state = persistence.get(measurement)
        if state is None:
            return 0.0
        error, fitted = state
        return model_a.persistence_phi_for_lead(lead, fitted) * error

    def _finalise_values(self, values: dict[str, Any], lead: int, persistence: dict) -> None:
        """Apply C3 to the learned measurements, then derive the dew point.

        In place. Humidity stays within [0, 100] %. The dew point is
        derived from the values as published (after the shift), so the
        three always agree; where temperature or humidity is missing the
        fused dew point stays.
        """
        from .models import model_a

        for m in self.LEARNED_MEASUREMENTS:
            if values.get(m) is None:
                continue
            delta = self._persistence_delta(m, lead, persistence)
            if delta:
                values[m] = values[m] + delta
                if m == "humidity":
                    values[m] = min(max(values[m], 0.0), 100.0)
        derived = model_a.dew_point_magnus(values.get("temperature"), values.get("humidity"))
        if derived is not None:
            values["dew_point"] = derived

    def _record_blend_comparison(
        self,
        *,
        now: datetime,
        latest_forecast: dict,
        bucket_lookup: dict,
        basis_by_source: Optional[dict] = None,
        persistence: Optional[dict] = None,
    ) -> None:
        """Write one paired comparison row per (target, measurement, lead).

        v0.4.0 (C3): blend_value is the PUBLISHED value, including the
        error-persistence shift for leads up to 6 h; the shift itself is
        stored alongside (persistence_delta), so the learned blend stays
        recoverable and phi is never fitted on its own output.

        Only Class A measurements participate. Class B and Class C have
        no local ground truth by definition — that is what makes them
        Class B and C — so there is nothing to reconcile them against and
        a comparison row for them would be a row that can never be
        scored. Recording them anyway, to be abandoned later, would
        inflate the pending count and make a stalled measurement look
        like a busy one.

        Never raises into the blend cycle: a failure to record the
        measurement must not stop the forecast the user actually sees.
        """
        from .models import model_a

        basis_by_source = basis_by_source or {}
        rows: list[tuple] = []
        for lead in BLEND_COMPARISON_LEAD_HOURS:
            target = (now + timedelta(hours=lead)).replace(
                minute=0, second=0, microsecond=0
            )
            for measurement in self.LEARNED_MEASUREMENTS:
                contributions = self._contributions_at(
                    measurement, target,
                    latest_forecast=latest_forecast,
                    bucket_lookup=bucket_lookup,
                )
                blend_value = model_a.blend(contributions)
                if blend_value is None:
                    continue
                delta = self._persistence_delta(measurement, int(lead), persistence or {})
                blend_value += delta

                contributors: dict[str, dict[str, Any]] = {}
                bases: list[str] = []
                for c in contributions:
                    debiased = model_a.debiased_value(c)
                    if debiased is None:
                        continue
                    # v0.3.1 (SWF-ICS-049): the basis recorded on the
                    # forecast row this contribution came from, not a
                    # guess derived from which provider serves the source.
                    #
                    # _comparison_basis used to test membership in
                    # OPEN_METEO_METADATA_MODELS — whether a source COULD
                    # have a run time, not whether one was obtained. When
                    # a metadata fetch failed, forecast_snapshots
                    # correctly recorded 'poll' while the comparison row
                    # claimed 'run'. Two rows describing the same forecast
                    # disagreed about its provenance, and only one of them
                    # was right.
                    source_basis = basis_by_source.get(
                        (c.source, measurement, target.isoformat()),
                        LEAD_TIME_BASIS_POLL,
                    )
                    bases.append(source_basis)
                    contributors[c.source] = {
                        "raw": round(c.raw_value, 4),
                        "debiased": round(debiased, 4),
                        "trusted": c.sample_count >= MIN_SAMPLES_TO_TRUST_BUCKET,
                        "samples": c.sample_count,
                        "basis": source_basis,
                    }
                if not contributors:
                    continue

                rows.append(
                    (
                        target.isoformat(),
                        measurement,
                        int(lead),
                        now.isoformat(),
                        self._comparison_basis(bases),
                        blend_value,
                        json.dumps(contributors, separators=(",", ":")),
                        delta,
                    )
                )

        if not rows:
            return
        try:
            inserted = self._db.insert_blend_comparisons_bulk(rows)
        except Exception:  # noqa: BLE001
            _LOGGER.exception(
                "Failed to record blend comparison rows; the forecast itself "
                "is unaffected"
            )
            return
        if inserted:
            _LOGGER.debug(
                "Blend comparison: %d new paired row(s) of %d candidate(s)",
                inserted, len(rows),
            )

    def _comparison_basis(self, bases) -> str:
        """'run' only if EVERY contributing row was actually run-relative.

        Deliberately all-or-nothing. A row whose lead offset is
        run-relative for two sources and poll-relative for three is not
        run-relative; calling it so would reintroduce the undeclared mix
        that ARC-04 is about. Since SRF and meteoblue expose no run time
        at all, most rows will read 'poll' — and that is the honest
        label, not a failure.

        v0.3.1 (SWF-ICS-049): takes the per-row bases actually recorded
        at storage time. It previously took source NAMES and inferred the
        basis from a constant, which was right only while every metadata
        fetch succeeded.
        """
        bases = list(bases)
        if not bases:
            return LEAD_TIME_BASIS_POLL
        if all(b == LEAD_TIME_BASIS_RUN for b in bases):
            return LEAD_TIME_BASIS_RUN
        return LEAD_TIME_BASIS_POLL

    def _blend_at(
        self,
        measurement: str,
        target_hour: datetime,
        *,
        latest_forecast: dict[tuple[str, str, str], tuple[float, datetime]],
        bucket_lookup: dict[tuple, Any],
    ) -> Optional[float]:
        """**v0.1.13**: pure in-memory lookup, no database access at all —
        both dicts are built once per cycle in _compute_blend from two
        bulk queries, not fetched here. Same blending math as before,
        just no longer paying for a round trip per (hour, measurement,
        source) combination.
        """
        from .models import model_a

        contributions = self._contributions_at(
            measurement, target_hour,
            latest_forecast=latest_forecast, bucket_lookup=bucket_lookup,
        )
        return model_a.blend(contributions)

    def _contributions_at(
        self,
        measurement: str,
        target_hour: datetime,
        *,
        latest_forecast: dict[tuple[str, str, str], tuple[float, datetime]],
        bucket_lookup: dict[tuple, Any],
    ) -> list[Any]:
        """Build the per-source contributions for one Class A cell.

        **v0.3.0 (W0/ARC-05).** Extracted verbatim from _blend_at, which
        now calls it. The paired comparison needs the same contribution
        list the blend used — the same weights, the same freshness
        scaling, the same cold-start decisions — and rebuilding it beside
        the blend would have produced a comparison that graded sources on
        numbers the blend never saw. Any divergence between the two would
        have been invisible in the output and fatal to the conclusion.

        This is a pure refactor: blend output is byte-identical to
        v0.2.8 for identical inputs, which tests/test_v0_3_0_w0.py
        asserts directly rather than assuming.
        """
        from .models import model_a

        now = model_a.utcnow()
        hour_of_day = target_hour.hour
        season = model_a.bucket_season(target_hour)
        target_iso = target_hour.replace(minute=0, second=0, microsecond=0).isoformat()

        contributions: list[model_a.SourceContribution] = []
        for source in ALL_FORECAST_SOURCES:
            entry = latest_forecast.get((source, measurement, target_iso))
            if entry is None:
                continue
            raw_value, issued_at = entry
            lead_time_bucket = model_a.derive_lead_time_bucket(issued_at, target_hour)
            bucket = bucket_lookup.get(
                (hour_of_day, season, lead_time_bucket, source, measurement)
            )
            if bucket is None:
                contributions.append(
                    model_a.SourceContribution(
                        source=source, raw_value=raw_value,
                        ema_bias=0.0, ema_weight=1.0, sample_count=0,
                    )
                )
            else:
                # v0.2.4 (SWF-024-003): scale the LEARNED weight by how
                # fresh this source's run is relative to its own cadence.
                #
                # Applied only to the learned branch. A cold-start source
                # has no learned weight to modulate, and its neutral
                # weight is already defined relative to the trusted set
                # (IND-01) — scaling it would break that relationship.
                #
                # issued_at is the time this run was first SEEN. Because
                # unchanged runs are deduplicated by fingerprint, a run
                # keeps its original issued_at across later polls, so
                # this is publication-observation time, within one poll
                # interval of availability. The provider's true
                # initialisation time is available from Open-Meteo's
                # metadata API and is the better signal; using it is a
                # pending refinement, documented in DEVELOPER.md.
                freshness = model_a.freshness_factor(
                    now - issued_at if issued_at is not None else None,
                    SOURCE_UPDATE_CADENCE.get(source),
                    max_boost=FRESHNESS_MAX_BOOST,
                    min_factor=FRESHNESS_MIN_FACTOR,
                    overdue_multiple=FRESHNESS_OVERDUE_MULTIPLE,
                    overdue_floor=FRESHNESS_OVERDUE_FLOOR,
                )
                contributions.append(
                    model_a.SourceContribution(
                        source=source, raw_value=raw_value,
                        ema_bias=bucket.ema_bias,
                        ema_weight=bucket.ema_weight * freshness,
                        sample_count=bucket.sample_count,
                    )
                )
        return contributions

    def _blend_by_class(
        self,
        measurement: str,
        target_hour: datetime,
        *,
        latest_forecast: dict,
        bucket_lookup: dict,
    ) -> Optional[float]:
        """Dispatch a measurement to the right combination strategy.

        v0.2.1 (SWF-P1-008). The single entry point for combining a
        measurement across sources, so a new parameter cannot silently
        inherit the wrong path by falling through.

        - Class A -> _blend_at(), the learned bias-corrected blend
        - Class B -> _fuse_class_b(), per-parameter strategy, no learning
        - Class C -> _resolve_categorical(), majority, never averaged
        """
        if measurement in self.LEARNED_MEASUREMENTS:
            return self._blend_at(
                measurement, target_hour,
                latest_forecast=latest_forecast, bucket_lookup=bucket_lookup,
            )
        if measurement in self.CATEGORICAL_MEASUREMENTS:
            return self._resolve_categorical(
                measurement, target_hour, latest_forecast
            )
        # v0.3.3: radiation is never fused one parameter at a time. Kept
        # out of MEASUREMENTS (it has its own output path, see
        # _compute_solar_forecast), but routed here defensively so that a
        # future caller can never reach the per-parameter path with it.
        if measurement in self.RADIATION_MEASUREMENTS:
            fused = self._fuse_radiation(
                self._radiation_triple_for(measurement), target_hour, latest_forecast
            )
            return fused[measurement] if fused else None
        return self._fuse_class_b(measurement, target_hour, latest_forecast)

    def _fuse_class_b(
        self, measurement: str, target_hour: datetime, latest_forecast: dict
    ) -> Optional[float]:
        """Combine a Class B parameter across sources, with no learning.

        v0.2.0. Deliberately does NOT consult bucket_stats: these
        parameters have no local ground truth, so any stored bias for
        them would be fabricated. See forecast_parameters.
        """
        from . import forecast_parameters as fp

        target_iso = target_hour.replace(
            minute=0, second=0, microsecond=0
        ).isoformat()
        values = [
            latest_forecast[(source, measurement, target_iso)][0]
            for source in ALL_FORECAST_SOURCES
            if (source, measurement, target_iso) in latest_forecast
        ]
        if not values:
            return None

        # Wind bearing is an angle: the arithmetic mean of 350 and 10 is
        # 180, exactly backwards. Handled by a circular mean.
        if measurement == "wind_bearing":
            return fp.fuse_wind_bearing(values)

        parameter = fp.get(measurement)
        if parameter is None:
            return None
        return parameter.fuse_values(values)

    def _resolve_categorical(
        self, measurement: str, target_hour: datetime, latest_forecast: dict
    ) -> Optional[float]:
        """Pick a categorical value by majority, never by averaging.

        v0.2.0 (architecture doc §6.3). Ties break toward the more severe
        code, on the reasoning that under-warning is the costlier error.
        """
        target_iso = target_hour.replace(
            minute=0, second=0, microsecond=0
        ).isoformat()
        values = [
            latest_forecast[(source, measurement, target_iso)][0]
            for source in ALL_FORECAST_SOURCES
            if (source, measurement, target_iso) in latest_forecast
        ]
        values = [v for v in values if v is not None]
        if not values:
            return None
        counts: dict[float, int] = {}
        for value in values:
            counts[value] = counts.get(value, 0) + 1
        best = max(counts.values())
        return max(v for v, c in counts.items() if c == best)

    @staticmethod
    def _radiation_triple_for(measurement: str) -> tuple[str, str, str]:
        for triple in RADIATION_TRIPLES:
            if measurement in triple:
                return triple
        raise ValueError(f"not a radiation parameter: {measurement!r}")

    def _fuse_radiation(
        self,
        triple: tuple[str, str, str],
        label_time: datetime,
        latest_forecast: dict,
    ) -> Optional[dict[str, Any]]:
        """Fuse one (GHI, DNI, DHI) triple at one labelled time.

        **v0.3.3.** The three components are physically linked:
        GHI = DHI + DNI * cos(solar zenith). Every model satisfies that
        identity within itself, and the zenith is the same for every
        model at a given place and time, so an arithmetic MEAN taken over
        the same set of models preserves it. Two rules keep that true:

        1. **Complete triples only.** A source contributes at this hour
           only if it supplies all three components. Averaging GHI over
           three models but DNI over two would produce a triple no model
           forecast and no physics allows.
        2. **One model run per triple.** All three components must come
           from the same run (identical issued_at). The freshest-row
           selection works per variable, so a run with a gap in one
           component would otherwise be patched with an older run's value.

        A median would violate the identity even over complete triples,
        which is why radiation never goes through _fuse_class_b.

        Returns the three fused values plus ``source_count``, or None
        when no source supplies a complete, same-run triple.
        """
        from . import forecast_parameters as fp

        label_iso = label_time.replace(minute=0, second=0, microsecond=0).isoformat()
        complete: list[list[float]] = []
        for source in ALL_FORECAST_SOURCES:
            members = [latest_forecast.get((source, name, label_iso)) for name in triple]
            if any(member is None for member in members):
                continue
            if len({member[1] for member in members}) != 1:
                continue
            values = [
                fp.PARAMETERS[name].validate(member[0])
                for name, member in zip(triple, members)
            ]
            if any(value is None for value in values):
                continue
            complete.append(values)
        if not complete:
            return None
        count = len(complete)
        fused: dict[str, Any] = {
            name: sum(row[index] for row in complete) / count
            for index, name in enumerate(triple)
        }
        fused["source_count"] = count
        return fused

    def _compute_solar_forecast(
        self, now: datetime, latest_forecast: dict
    ) -> dict[str, Any]:
        """Location-level solar radiation for downstream consumers.

        **v0.3.3.** One entry per hour, keyed by the hour's START, with
        explicit semantics so no consumer has to know provider labelling:

        - ``ghi``/``dni``/``dhi``: average over [period_start, period_end).
          Open-Meteo labels an average at the END of its hour, so the
          value for the hour starting at T is the one labelled T + 1 h.
          Getting this wrong shifts every solar curve by an hour.
        - ``ghi_instant``/``dni_instant``/``dhi_instant``: value at
          period_start exactly.
        - ``sources`` / ``instant_sources``: how many models supplied a
          complete triple. Fewer further out: ICON-CH1 ends ~33 h,
          ICON-D2 ~48 h, ICON-CH2 ~120 h.

        No tilted irradiance: panel geometry belongs to the consumer.
        """
        averaged_triple, instant_triple = RADIATION_TRIPLES
        hours: list[dict[str, Any]] = []
        for offset in range(self.FORECAST_HOURS_AHEAD):
            start = now + timedelta(hours=offset)
            end = start + timedelta(hours=1)
            averaged = self._fuse_radiation(averaged_triple, end, latest_forecast)
            instant = self._fuse_radiation(instant_triple, start, latest_forecast)
            if averaged is None and instant is None:
                continue
            entry: dict[str, Any] = {
                "period_start": start.isoformat(),
                "period_end": end.isoformat(),
            }
            if averaged is not None:
                entry.update({name: round(averaged[name], 1) for name in averaged_triple})
                entry["sources"] = averaged["source_count"]
            if instant is not None:
                entry.update({name: round(instant[name], 1) for name in instant_triple})
                entry["instant_sources"] = instant["source_count"]
            hours.append(entry)
        current = (
            hours[0] if hours and hours[0]["period_start"] == now.isoformat() else {}
        )
        return {"current": current, "hourly": hours}

    def _compute_srf_irradiance(
        self, now: datetime, latest_forecast: dict
    ) -> dict[str, Any]:
        """SRF's own global irradiance, as a separate single-source series.

        **v0.3.3.** Stored since v0.2.0 (as srf_irradiance) and never read.
        Exposed on its own, NOT fused with the GHI triple: SRF supplies one
        value with no direct/diffuse split, so mixing it in would break the
        triple's physical consistency. Its value is that it is the one
        radiation source outside the ICON model family.

        **v0.3.4: keyed by period, like the solar series.** v0.3.3 passed
        SRF's timestamps through uninterpreted, because SRF does not
        document its convention. Measured against the MeteoSwiss Taenikon
        pyranometer (6-11 Oct 2026, 61 daylight hours) SRF labels each value
        at the END of the interval it describes: read as such, its hourly
        error fell from 98 to 66 W/m2 and its correlation rose from 0.70 to
        0.84; its daily peak sat an hour after solar noon every day before.
        So a value labelled T describes [T - span, T), exactly the
        convention Open-Meteo uses for its radiation averages, and the
        series now carries the same period_start / period_end keys as
        data["solar"]. Consumers must not shift it again.

        span is the gap to SRF's previous label: 1 h inside SRF's hourly
        window, 3 h beyond it. The first label of the window falls back to
        the gap to the next label (SRF's grid is regular), else 1 h.
        """
        labelled: list[tuple[datetime, float]] = []
        for offset in range(self.FORECAST_HOURS_AHEAD + 1):
            label = now + timedelta(hours=offset)
            row = latest_forecast.get((SOURCE_SRF, "srf_irradiance", label.isoformat()))
            if row is None:
                continue
            value = provider_validation.validate_forecast_value("srf_irradiance", row[0])
            if value is None:
                continue
            labelled.append((label, value))

        series: list[dict[str, Any]] = []
        for i, (label, value) in enumerate(labelled):
            if i > 0:
                span = label - labelled[i - 1][0]
            elif len(labelled) > 1:
                span = labelled[1][0] - label
            else:
                span = timedelta(hours=1)
            span = min(span, timedelta(hours=3))  # never stretch across a data gap
            period_start = label - span
            if label <= now:
                continue  # interval already over: not part of the forecast
            series.append({
                "period_start": period_start.isoformat(),
                "period_end": label.isoformat(),
                "value": round(value, 1),
            })
        current = None
        if series:
            first_start = datetime.fromisoformat(series[0]["period_start"])
            if first_start <= now:
                current = series[0]["value"]
        return {"current": current, "hourly": series}

    def _compute_blend(self) -> dict[str, Any]:
        from .models import model_a
        from .storage.db import BucketStats

        now = model_a.utcnow().replace(minute=0, second=0, microsecond=0)
        end = now + timedelta(hours=self.FORECAST_HOURS_AHEAD)

        # Two bulk queries for the whole cycle, replacing what used to be
        # up to ~8,400 individual round trips — see the class docstring.
        raw_rows = self._db.get_forecast_snapshots_in_window(
            start_valid_at=now.isoformat(), end_valid_at=end.isoformat()
        )
        latest_forecast: dict[tuple[str, str, str], tuple[float, datetime]] = {}
        basis_by_source: dict[tuple[str, str, str], str] = {}
        for row in raw_rows:
            if row["value"] is None:
                continue
            key = (row["source"], row["variable"], row["valid_at"])
            if key in latest_forecast:
                continue  # already have the freshest (rows are issued_at DESC)
            latest_forecast[key] = (row["value"], datetime.fromisoformat(row["issued_at"]))
            # v0.3.1 (SWF-ICS-049): carry each row's RECORDED lead-time
            # basis alongside its value, so the paired comparison can
            # state provenance instead of inferring it. Keyed identically
            # to latest_forecast, so the two cannot drift apart.
            basis_by_source[key] = (
                row["lead_time_basis"] if "lead_time_basis" in row.keys()
                else LEAD_TIME_BASIS_POLL
            )

        bucket_rows = self._db.get_all_bucket_stats()
        bucket_lookup: dict[tuple, BucketStats] = {}
        for row in bucket_rows:
            key = (
                row["hour_of_day"], row["season"], row["lead_time_bucket"],
                row["source"], row["measurement"],
            )
            bucket_lookup[key] = BucketStats(
                ema_bias=row["ema_bias"], ema_abs_error=row["ema_abs_error"],
                ema_weight=row["ema_weight"], sample_count=row["sample_count"],
                last_updated=row["last_updated"],
            )

        # v0.2.1 fix (SWF-P1-008), CRITICAL: route each measurement by its
        # parameter class.
        #
        # v0.2.0 added _fuse_class_b() and _resolve_categorical() and then
        # never called them — every measurement still went through
        # _blend_at(), the learned-bias path. For Class B parameters no
        # bucket_stats exist, so each source fell into the cold-start
        # branch (ema_bias 0.0, weight = reference) and the result was a
        # plain arithmetic MEAN.
        #
        # So the entire AR-03 fix was inert: precipitation was still being
        # averaged (mean of [0, 0, 8] = 2.67 mm of drizzle no model
        # forecast), gusts were still means of peaks, and wind bearing was
        # still linearly averaged — 350 deg and 10 deg giving 180 deg,
        # exactly backwards.
        #
        # The v0.2.0 tests exercised the strategies directly and passed,
        # which is the same failure shape recorded in the remediation
        # audit's section 9.8: the test's notion of success was
        # satisfiable without the code being reachable. There is now an
        # integration test that asserts the routing itself.
        current = {
            m: self._blend_by_class(
                m, now, latest_forecast=latest_forecast, bucket_lookup=bucket_lookup
            )
            for m in self.MEASUREMENTS
        }
        # v0.4.0 (C3): the latest observed error and the fitted phi per
        # measurement; empty until enough comparison history exists.
        persistence = self._persistence_state(now)
        self._finalise_values(current, 0, persistence)

        # v0.1.14 fix: ExpertWeightSensor used to call self._db.get_bucket_stats()
        # directly inside its native_value property — a plain (non-
        # CoordinatorEntity) property that HA polls directly on the event
        # loop, completely bypassing the executor-job pattern used
        # everywhere else in this project. Computed here instead, for
        # free — bucket_lookup is already fetched above for the blend
        # itself, so extracting the "current hour/season/short lead time"
        # weight per source costs nothing extra.
        from .const import LEAD_TIME_SHORT
        from .models import model_a as _model_a_for_weights

        season_now = _model_a_for_weights.bucket_season(now)
        expert_weights: dict[str, Optional[float]] = {}
        for source in ALL_FORECAST_SOURCES:
            bucket = bucket_lookup.get(
                (now.hour, season_now, LEAD_TIME_SHORT, source, "temperature")
            )
            expert_weights[source] = bucket.ema_weight if bucket else None

        hourly_forecast: list[dict[str, Any]] = []
        for i in range(self.FORECAST_HOURS_AHEAD):
            target = now + timedelta(hours=i)

            # v0.2.1 (SWF-P1-008): every measurement now goes through the
            # class dispatch, so Class B parameters get their own fusion
            # strategy here too. Previously this loop called _blend_at()
            # directly for each of five hard-coded names, which meant the
            # hourly forecast could never carry the twelve parameters
            # v0.2.0 added.
            def blend(measurement: str, _t=target):
                return self._blend_by_class(
                    measurement, _t,
                    latest_forecast=latest_forecast, bucket_lookup=bucket_lookup,
                )

            values = {m: blend(m) for m in self.MEASUREMENTS}
            # v0.4.0: error persistence (C3, leads 1-6 h) and the dew
            # point derived from the published temperature/humidity (C4).
            self._finalise_values(values, i, persistence)
            # Skip hours with literally nothing from any source — no
            # point showing an all-None row, and sources with shorter
            # horizons (CH1's ~33-45h) will naturally taper off rather
            # than every hour having full coverage.
            if all(v is None for v in values.values()):
                continue

            is_daytime = self._is_daytime_at(target)
            entry: dict[str, Any] = {
                "datetime": target.isoformat(),
                "native_temperature": values.get("temperature"),
                "humidity": values.get("humidity"),
                "native_pressure": values.get("pressure"),
                "native_precipitation": values.get("precip"),
                "native_wind_speed": values.get("wind_speed"),
                # v0.2.1: the standard Home Assistant Forecast fields that
                # v0.2.0 started fusing but never published. Every one of
                # these is a documented member of HA's Forecast TypedDict,
                # so they reach any card through the normal contract — no
                # custom fields, no sensor entities needed (review AR-04).
                "native_dew_point": values.get("dew_point"),
                "native_apparent_temperature": values.get("apparent_temperature"),
                "native_wind_gust_speed": values.get("wind_gust_speed"),
                "wind_bearing": values.get("wind_bearing"),
                "cloud_coverage": values.get("cloud_coverage"),
                # v0.3.4: cloud cover by layer. NOT members of Home
                # Assistant's Forecast TypedDict, so cards ignore them;
                # weather.get_forecasts passes extra keys through
                # unchanged, which is where the consumer reads them.
                # Same percent scale and same "at the labelled hour"
                # meaning as cloud_coverage. Dropped like every other key
                # when no source has a value (ICON horizon ~5 days).
                "cloud_coverage_low": values.get("cloud_coverage_low"),
                "cloud_coverage_mid": values.get("cloud_coverage_mid"),
                "cloud_coverage_high": values.get("cloud_coverage_high"),
                "uv_index": values.get("uv_index"),
                # v0.2.1: resolve_condition prefers the provider's own WMO
                # code and explicit snowfall over inference — see
                # models/model_a.resolve_condition.
                "condition": model_a.resolve_condition(
                    weather_code=values.get("weather_code"),
                    precip=values.get("precip"),
                    snowfall=values.get("snowfall"),
                    temperature=values.get("temperature"),
                    humidity=values.get("humidity"),
                    cloud_coverage=values.get("cloud_coverage"),
                    is_daytime=is_daytime,
                ),
            }
            precip_probability = values.get("precip_probability")
            if precip_probability is not None:
                # HA types this one as int.
                entry["precipitation_probability"] = int(round(precip_probability))
            hourly_forecast.append(
                {k: v for k, v in entry.items() if v is not None or k == "datetime"}
            )

        # v0.2.4 (SWF-024-001): record the blend's own output so it can
        # be reconciled against observations exactly like a provider.
        #
        # This is what makes the fusion falsifiable. If the blend's
        # learned ema_abs_error does not undercut the best single
        # source's, the bias correction is not earning its complexity —
        # and that is the single most valuable thing this project could
        # discover about itself.
        blend_rows = []
        issued_at_iso = now.isoformat()
        for lead in BLEND_VERIFICATION_LEAD_HOURS:
            target = now + timedelta(hours=lead)
            target_iso = target.isoformat()
            for measurement in self.LEARNED_MEASUREMENTS:
                value = self._blend_by_class(
                    measurement, target,
                    latest_forecast=latest_forecast, bucket_lookup=bucket_lookup,
                )
                if value is None:
                    continue
                blend_rows.append(
                    (SOURCE_BLEND, issued_at_iso, target_iso, measurement,
                     value, "blend_verification")
                )
        # v0.4.0: once per issue hour. `now` is truncated to the hour and
        # the blend runs every 10 minutes, so these rows used to be stored
        # six times per hour with the same issued_at (62,000 duplicates on
        # a real installation), each one then learned separately.
        if blend_rows and not self._db.has_blend_verification(issued_at_iso, blend_rows[0][2]):
            self._db.insert_forecast_snapshots_bulk(blend_rows)

        # v0.3.0 (W0/ARC-05): the paired comparison.
        #
        # Same target hour, same lead offset, same measurement, blend and
        # every source on ONE row. The rows above (v0.2.4) stay because
        # they still feed the blend's own bucket_stats entry, which is a
        # legitimate thing to know; what they cannot support is the
        # comparison, for the reasons set out in const.py.
        self._record_blend_comparison(
            now=now,
            latest_forecast=latest_forecast,
            bucket_lookup=bucket_lookup,
            basis_by_source=basis_by_source,
            persistence=persistence,
        )

        return {
            "current": current,
            # v0.4.0 (C3): what the short-range shift is based on, per
            # measurement — for diagnostics and the release audit.
            "persistence": {
                m: {"error": round(p[0], 3),
                    "phi": {str(k): round(v, 3) for k, v in sorted(p[1].items())}}
                for m, p in persistence.items()
            },
            "expert_weights": expert_weights,
            "hourly_forecast": hourly_forecast,
            # v0.3.3: solar radiation for downstream consumers, and
            # SRF's independent irradiance. Built from the same
            # latest_forecast dict — no extra database access.
            "solar": self._compute_solar_forecast(now, latest_forecast),
            "srf_irradiance": self._compute_srf_irradiance(now, latest_forecast),
            # Built from the same hourly data above — no extra DB access,
            # just reshaped, per the request to have precipitation (mm)
            # available at daily and twice-daily granularity too, not just
            # hourly.
            # v0.1.15 fix: these used to always group by UTC calendar day
            # regardless of the configured local timezone — confirmed by
            # an outside code review. dt_util.now().tzinfo is the same
            # proven pattern already used for meteoblue/Meteonomiqs's own
            # local-time fixes (v0.1.6/v0.1.15), not a new API.
            "daily_forecast": model_a.aggregate_daily_forecast(
                hourly_forecast, local_tz=dt_util.now().tzinfo
            ),
            "twice_daily_forecast": model_a.aggregate_twice_daily_forecast(
                hourly_forecast, local_tz=dt_util.now().tzinfo
            ),
        }


class ModelALearningCoordinator(DataUpdateCoordinator):
    """Model A's actual learning step — periodically compares past
    forecasts against what the station actually measured, and folds the
    result into bucket_stats via the EMA.

    **v0.1.7: closes a real gap found during review.**
    `models.model_a.update_bucket_ema` and `storage.db.upsert_bucket_stats`
    existed and were unit-tested in isolation since early in this
    project, but nothing in production code ever actually called them.
    Without this coordinator, `bucket_stats` would stay empty forever —
    not just during a cold-start window — meaning Model A's blend was
    only ever an unweighted average of raw forecasts, never applying the
    learned bias correction that's the actual point of the project.

    Runs every 20 minutes (bias correction is a slow-moving statistic;
    this doesn't need to be frequent) and does the entire batch — finding
    due forecast rows, fetching candidate station readings, matching,
    and updating every bucket — inside one executor job, the same
    pattern as ModelABlendCoordinator.
    """

    RECONCILIATION_INTERVAL = timedelta(minutes=20)
    # Only measurements the local station can actually confirm — precip
    # and wind_speed have no ground truth yet (station has no rain/wind
    # sensors), so forecasts for those are stored but never reconciled.
    RECONCILIATION_MEASUREMENTS = ("temperature", "humidity", "pressure")
    # How far back to look on the very first run ever (no watermark yet).
    # 14 days comfortably covers every source's forecast horizon
    # (meteoblue's ~7-10 days is the longest) without trying to reconcile
    # an unbounded amount of history in one go.
    INITIAL_LOOKBACK = timedelta(days=14)
    # v0.1.15 fix: how long to keep retrying a row that couldn't find a
    # matching station reading, before treating the gap as permanent and
    # letting the watermark advance past it. Without this, the watermark
    # used to advance to "now" unconditionally every cycle regardless of
    # skipped rows — a station outage lasting even a few minutes longer
    # than the matching tolerance would permanently drop that hour's
    # learning sample forever, with no distinction between "genuinely
    # unrecoverable" and "just hasn't been retried yet". Confirmed by an
    # outside code review against this exact loop. 48 hours gives several
    # retry cycles (every 20 minutes) before concluding a gap is real,
    # without letting the retry window grow unbounded if a gap turns out
    # to be permanent.
    RETRY_GIVE_UP_AGE = timedelta(hours=48)

    def __init__(
        self,
        hass: HomeAssistant,
        db: SwissWeatherDB,
        *,
        reconcile_lock: Optional[asyncio.Lock] = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name="swissweather_fusion_learning",
            update_interval=self.RECONCILIATION_INTERVAL,
        )
        self._db = db
        self.last_reconciled_count: int = 0
        # v0.1.28 (SWF-P1-007): cached for ForecastAccuracySensor, so no
        # entity has to touch the database from the event loop.
        self.temperature_mae: Optional[dict[str, Any]] = None
        # v0.2.4 (SWF-024-005): cached for the learning-progress sensor.
        self.learning_progress: Optional[dict[str, Any]] = None
        # v0.3.0 (W0/ARC-05): the paired blend-vs-source report, recomputed
        # once per reconciliation cycle and cached here. Same off-loop
        # discipline as temperature_mae above (v0.1.28, SWF-P1-007) — a
        # sensor property must never touch SQLite from the event loop.
        self.blend_comparison: Optional[dict[str, Any]] = None
        # v0.1.24 fix (P2-03 / P2-04): ONE lock, shared with the other
        # coordinator that writes the same tables.
        #
        # Every SwissWeatherDB method takes self._lock individually, but
        # reconciliation's logical read-modify-write spans several
        # separate locked calls, and RetentionCoordinator can delete rows
        # in between them. Per-statement locking does not make a
        # multi-step read snapshot-consistent. A shared object rather
        # than two independent locks is the whole point — two
        # uncoordinated locks would serialize nothing against each other.
        #
        # Falls back to a private lock when none is injected, so each
        # coordinator remains independently constructible in tests.
        self._reconcile_lock = reconcile_lock or asyncio.Lock()
        # v0.3.6: see _SingleFlight and _async_update_data.
        self._flight = _SingleFlight("learning")

    async def _async_update_data(self) -> Optional[datetime]:
        # v0.1.14: same defense-in-depth backstop as every other
        # coordinator now has.
        #
        # v0.3.6: the shared lock is now held until the reconciliation
        # job has really FINISHED, not merely until this coroutine stopped
        # waiting for it. Before, a timeout released the lock while the
        # executor thread was still reading and writing, so retention
        # could delete rows in the middle of a reconciliation batch —
        # exactly what the shared lock exists to prevent (P2-04). The
        # release is now tied to the job's completion; a timeout still
        # reports the slow cycle, and the next cycle skips rather than
        # queueing a second job behind the first.
        if self._flight.busy:
            _LOGGER.warning(
                "Learning cycle skipped: the previous reconciliation is "
                "still running"
            )
            return self.data
        await self._reconcile_lock.acquire()
        try:
            future = self._flight.start(
                self.hass.async_add_executor_job(self._reconcile)
            )
        except BaseException:
            self._reconcile_lock.release()
            raise
        future.add_done_callback(lambda _f: self._reconcile_lock.release())
        try:
            return await self._flight.wait(future, 120)
        except TimeoutError as err:
            raise UpdateFailed(
                "Learning reconciliation exceeded 120 s; it continues in "
                "the background and the next cycle starts after it ends"
            ) from err

    def _compute_learning_progress(self) -> dict[str, Any]:
        """How much of the learned state is actually usable yet.

        **v0.2.4 (SWF-024-005).** The accuracy numbers alone cannot
        distinguish "learning has finished and this is the achievable
        error" from "learning has not started and these are raw provider
        values". Sample counts are the only thing that separates them.

        A bucket below MIN_SAMPLES_TO_TRUST_BUCKET contributes at the
        cold-start weight, which means bias correction is doing nothing
        for it. `trusted_pct` is therefore the share of buckets that are
        genuinely working.

        The denominator is buckets that EXIST, not the ~4,300 the key
        space allows. Most of that space is never reachable — ICON-CH1
        only forecasts 33 hours, so it can have no long-lead buckets at
        all — and dividing by an unreachable total would report a
        permanently low number that never means anything.
        """
        rows = self._db.get_all_bucket_stats()
        total = 0
        trusted = 0
        for row in rows:
            total += 1
            if (row["sample_count"] or 0) >= MIN_SAMPLES_TO_TRUST_BUCKET:
                trusted += 1
        return {
            "buckets_total": total,
            "buckets_trusted": trusted,
            "trusted_pct": round(100.0 * trusted / total, 1) if total else 0.0,
        }

    def _compute_temperature_mae(self) -> Optional[dict[str, Any]]:
        """Sample-count-weighted mean absolute error across temperature buckets.

        Synchronous by design — only ever called from inside the executor
        job that _reconcile() already runs in.

        Weighted by sample_count so a bucket with three observations does
        not carry the same authority as one with three hundred. Returns
        None only when nothing has genuinely been learned yet, which on a
        fresh install is the honest answer.

        v0.1.28 (SWF-P1-007): note this iterates sqlite3.Row objects.
        v0.1.24's version called `.items()` on the same list as though it
        were a dict, raised AttributeError on every call, and had that
        swallowed by a blanket `except Exception: return None` — so the
        sensor silently showed nothing for four releases while looking
        implemented. No blanket except here: a failure in reconciliation
        should surface, not hide.
        """
        rows = self._db.get_all_bucket_stats()

        total_weighted = 0.0
        total_samples = 0
        buckets = 0
        for row in rows:
            if row["measurement"] != "temperature":
                continue
            sample_count = row["sample_count"] or 0
            if sample_count <= 0:
                continue
            total_weighted += (row["ema_abs_error"] or 0.0) * sample_count
            total_samples += sample_count
            buckets += 1

        if total_samples == 0:
            return None

        # v0.2.4 (SWF-024-001): alongside the provider average, report
        # the BLEND's own learned error and the best single source's.
        #
        # These three numbers together answer the question this project
        # could not previously ask: does fusion beat its inputs? If
        # blend_mae does not undercut best_source_mae, the learned bias
        # correction is not earning its complexity.
        per_source: dict[str, tuple[float, int]] = {}
        for row in rows:
            if row["measurement"] != "temperature":
                continue
            count = row["sample_count"] or 0
            if count <= 0:
                continue
            weighted, seen = per_source.get(row["source"], (0.0, 0))
            per_source[row["source"]] = (
                weighted + (row["ema_abs_error"] or 0.0) * count, seen + count
            )
        source_mae = {
            src: weighted / seen for src, (weighted, seen) in per_source.items() if seen
        }
        blend_mae = source_mae.pop(SOURCE_BLEND, None)
        best_source = min(source_mae.items(), key=lambda kv: kv[1]) if source_mae else None

        return {
            "value": round(total_weighted / total_samples, 3),
            "bucket_count": buckets,
            "sample_count": total_samples,
            "blend_mae": round(blend_mae, 3) if blend_mae is not None else None,
            "best_source": best_source[0] if best_source else None,
            "best_source_mae": round(best_source[1], 3) if best_source else None,
            # v0.3.0 (W0/ARC-05): `blend_beats_best_source` was REMOVED
            # from this dict rather than left in place beside its
            # replacement.
            #
            # It compared two sample-count-weighted averages drawn from
            # different populations at different lead-time distributions,
            # and credited the blend with a post-hoc debiasing the
            # published forecast never receives. It could therefore read
            # True while the shipped product was worse than its best
            # input. Keeping it "for continuity" would have left a
            # plausible-looking boolean next to the correct one, and the
            # wrong one is the shorter name.
            #
            # The two figures below are kept: they are honest statements
            # about what bucket_stats holds, and per-source MAE remains
            # useful. What they cannot support is the comparison, which
            # now lives in ModelALearningCoordinator.blend_comparison.
            "superseded_by": "blend_comparison",
        }

    def _reconcile_blend_comparison(
        self, now: datetime, candidates_by_measurement: dict
    ) -> None:
        """Attach the observation to every comparison row whose hour has passed.

        v0.3.0 (W0/ARC-05). Reuses the station observations already
        loaded for bucket reconciliation rather than re-querying — same
        batching discipline as the surrounding method, and it guarantees
        the comparison is scored against exactly the observations the
        buckets were, not a separately-fetched set that could differ at
        the edges.

        Rows older than RETRY_GIVE_UP_AGE with still no observation are
        marked 'abandoned' rather than left pending forever, so a station
        outage cannot make the pending count grow without bound.
        """
        from .models import model_a

        pending = self._db.get_pending_blend_comparisons(now.isoformat())
        if not pending:
            return

        reconciled: list[tuple[float, str, int]] = []
        abandoned: list[int] = []
        now_iso = now.isoformat()
        for row in pending:
            measurement = row["measurement"]
            candidates = candidates_by_measurement.get(measurement)
            valid_at = datetime.fromisoformat(row["valid_at"])
            actual = None
            if candidates:
                actual = model_a.find_nearest_observation(
                    target=valid_at, candidates=candidates
                )
            if actual is None:
                if (now - valid_at) >= self.RETRY_GIVE_UP_AGE:
                    abandoned.append(row["id"])
                continue
            reconciled.append((actual, now_iso, row["id"]))

        if reconciled or abandoned:
            self._db.apply_blend_comparison_batch(reconciled, abandoned)

        # Bound the table independently of purge_days. See
        # SwissWeatherDB.trim_blend_comparison for why this does not
        # simply defer to retention like every other table.
        self._db.trim_blend_comparison(BLEND_COMPARISON_MAX_ROWS)

        _LOGGER.debug(
            "Blend comparison: %d row(s) scored, %d abandoned, %d still pending",
            len(reconciled), len(abandoned),
            len(pending) - len(reconciled) - len(abandoned),
        )

    def _compute_blend_comparison_report(self) -> Optional[dict[str, Any]]:
        """The paired verdict, as a plain dict for the sensor and diagnostics.

        Returns a dict even when there is no verdict yet — with
        total_pairs and per-cell sample counts included — so that "not
        enough data" and "this broke" are distinguishable by the reader.
        Returning None for both was the v0.1.28 defect (SWF-P1-007) that
        hid a broken sensor for four releases.
        """
        from .models.comparison import build_report

        rows = self._db.get_reconciled_blend_comparisons(
            limit=BLEND_COMPARISON_MAX_ROWS
        )
        report = build_report(rows, min_samples=BLEND_COMPARISON_MIN_SAMPLES)
        return report.as_dict()

    def _reconcile(self) -> datetime:
        """Synchronous — only ever called via the executor job above.

        v0.1.23 fix (L-01/L-02): rewritten around per-row
        reconciliation_status instead of a single global watermark. See
        SwissWeatherDB.get_pending_forecast_snapshots()/
        mark_forecast_snapshots_status() for the storage-layer half of
        this fix and the full rationale. The behavioral guarantee this
        gives: a row is folded into bucket_stats at most once, ever
        (fixes L-01's re-learning), and a row is never permanently
        unreachable just because other rows near it were already
        processed (fixes L-02's silently-dropped late arrivals).
        """
        from .models import model_a
        from .storage.db import BucketKey

        now = model_a.utcnow()
        until_iso = now.isoformat()

        pending_rows = self._db.get_pending_forecast_snapshots(
            until_ts=until_iso,
            measurements=self.RECONCILIATION_MEASUREMENTS,
        )
        if not pending_rows:
            self.last_reconciled_count = 0
            return now

        # One station-observation query for the whole batch (padded by
        # the matching tolerance on each side), not one query per forecast
        # row — matches the batching approach already used elsewhere in
        # this project (e.g. ModelABlendCoordinator). The lower bound uses
        # INITIAL_LOOKBACK as a safety margin: pending_rows could in
        # principle span further back than "now - tolerance" if something
        # was pending for a long time, but station_observations itself is
        # purged on the same RetentionCoordinator schedule, so anything
        # genuinely that old has no station data left to match against
        # anyway — this bound just keeps the query itself bounded.
        earliest_pending_valid_at = min(
            datetime.fromisoformat(r["valid_at"]) for r in pending_rows
        )
        tolerance = timedelta(minutes=model_a.RECONCILIATION_TOLERANCE_MINUTES)
        lookback_floor = now - self.INITIAL_LOOKBACK - tolerance
        station_query_start = max(earliest_pending_valid_at - tolerance, lookback_floor)
        station_rows = self._db.get_station_observations_between(
            station_query_start.isoformat(), (now + tolerance).isoformat()
        )
        candidates_by_measurement: dict[str, list[tuple[datetime, Any]]] = {
            "temperature": [],
            "humidity": [],
            "pressure": [],
        }
        for row in station_rows:
            ts = datetime.fromisoformat(row["ts"])
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            # v0.3.1 (SWF-ICS-043): a measurement stamped in the future
            # cannot be ground truth for a forecast of the past. The query
            # window deliberately extends past `now` by a tolerance, so a
            # clock-skewed or restored row can land inside it, and
            # find_nearest_observation would happily select it for a
            # target near the boundary. Model B already guards this; Model
            # A did not.
            if ts > now:
                continue
            candidates_by_measurement["temperature"].append((ts, row["temperature"]))
            candidates_by_measurement["humidity"].append((ts, row["humidity"]))
            candidates_by_measurement["pressure"].append((ts, row["pressure"]))

        reconciled_count = 0
        reconciled_ids: list[int] = []
        skipped_ids: list[int] = []
        # v0.1.24 (P0-01): accumulated during the loop, applied atomically
        # at the end. bucket_updates is keyed so that repeated hits on one
        # bucket within a batch collapse to a single final write;
        # pending_bucket_state carries the in-flight EMA state those
        # repeats must build on.
        bucket_updates: dict[BucketKey, tuple] = {}
        pending_bucket_state: dict[BucketKey, tuple[float, float, int]] = {}
        # v0.4.0 (C2): first pass — match observations and build each
        # row's bucket key, so the number of rows per (bucket, target
        # hour) is known before any of them is learned. That number, k,
        # sets each row's alpha (model_a.alpha_for_samples): the k rows
        # for one target hour together count as one day of the bucket.
        matched: list[tuple[Any, BucketKey, float, datetime]] = []
        for fs_row in pending_rows:
            if fs_row["value"] is None:
                # The stored forecast value itself is null — this can
                # never change no matter how many times it's retried, so
                # there's nothing to gain by leaving it 'pending' forever.
                skipped_ids.append(fs_row["id"])
                continue
            measurement = fs_row["variable"]
            valid_at = datetime.fromisoformat(fs_row["valid_at"])
            issued_at = datetime.fromisoformat(fs_row["issued_at"])

            actual_value = model_a.find_nearest_observation(
                target=valid_at, candidates=candidates_by_measurement[measurement]
            )
            if actual_value is None:
                if (now - valid_at) >= self.RETRY_GIVE_UP_AGE:
                    # Old enough that this gap is treated as permanent
                    # (e.g. a genuine, lasting station outage) — mark it
                    # 'skipped' so it stops being selected every cycle.
                    skipped_ids.append(fs_row["id"])
                # else: still young enough to retry — leave it 'pending'
                # and it will be picked up again next cycle, same as
                # every other still-pending row (no separate watermark
                # bookkeeping needed: per-row status IS the retry state).
                continue

            key = BucketKey(
                hour_of_day=valid_at.hour,
                season=model_a.bucket_season(valid_at),
                lead_time_bucket=model_a.derive_lead_time_bucket(issued_at, valid_at),
                source=fs_row["source"],
                measurement=measurement,
            )
            matched.append((fs_row, key, actual_value, valid_at))

        rows_per_target: dict[tuple[BucketKey, datetime], int] = {}
        for _row, key, _actual, valid_at in matched:
            rows_per_target[(key, valid_at)] = rows_per_target.get((key, valid_at), 0) + 1

        for fs_row, key, actual_value, valid_at in matched:
            # v0.1.24 fix (P0-01): consult this batch's own in-flight
            # results before falling back to the database.
            #
            # A naive "defer every write, commit once" implementation
            # breaks same-batch, same-bucket sequencing: two rows landing
            # in the same bucket_stats key within one reconciliation
            # batch must build on each other's result, not both read the
            # same stale pre-batch state and then have one silently
            # overwrite the other. Since a bucket is
            # (hour, season, lead_time, source, measurement) and a batch
            # routinely contains many hours of one source's forecast,
            # this is a common case rather than a corner one.
            pending_state = pending_bucket_state.get(key)
            if pending_state is not None:
                previous_bias, previous_abs_error, previous_sample_count = pending_state
            else:
                existing = self._db.get_bucket_stats(key)
                if existing is None:
                    previous_bias, previous_abs_error, previous_sample_count = 0.0, 0.0, 0
                else:
                    previous_bias = existing.ema_bias
                    previous_abs_error = existing.ema_abs_error
                    previous_sample_count = existing.sample_count

            result = model_a.update_bucket_ema(
                previous_bias=previous_bias,
                previous_abs_error=previous_abs_error,
                previous_sample_count=previous_sample_count,
                forecast_value=fs_row["value"],
                actual_value=actual_value,
                lead_time_bucket=key.lead_time_bucket,
                alpha=model_a.alpha_for_samples(rows_per_target[(key, valid_at)]),
            )
            pending_bucket_state[key] = (
                result.ema_bias,
                result.ema_abs_error,
                result.sample_count,
            )
            bucket_updates[key] = (
                key,
                result.ema_bias,
                result.ema_abs_error,
                result.ema_weight,
                result.sample_count,
                now.isoformat(),
            )
            reconciled_count += 1
            reconciled_ids.append(fs_row["id"])

        # v0.1.24 fix (P0-01), CRITICAL: every EMA write and every status
        # transition for this cycle is applied in ONE transaction.
        #
        # Previously upsert_bucket_stats() committed per row inside the
        # loop above, while the two mark_forecast_snapshots_status()
        # calls ran once at the end. A crash between those two points
        # left bucket_stats already updated for rows still marked
        # 'pending' — so the next cycle re-selected them and folded them
        # into the EMA a second time. That is the same double-counting
        # the v0.1.23 reconciliation_status redesign was built to
        # eliminate, arriving through a crash boundary instead of through
        # watermark arithmetic. An EMA cannot un-absorb a duplicated
        # sample, so there is no recovery after the fact.
        #
        # This is still the point of no return: once a row's status
        # leaves 'pending', get_pending_forecast_snapshots() can never
        # select it again. The difference is that now it leaves 'pending'
        # if and only if its learning was also committed.
        self._db.apply_reconciliation_batch(
            list(bucket_updates.values()), reconciled_ids, skipped_ids
        )

        # v0.1.28 fix (SWF-P1-007): the headline accuracy figure is
        # computed HERE, inside the executor job that already holds the
        # database, and cached for the sensor to read.
        #
        # v0.1.24's P3-02 fix had ForecastAccuracySensor.native_value
        # query SQLite directly from a property. Home Assistant polls
        # that property on the event loop roughly every 30 seconds, so
        # it was blocking database I/O on the loop — the same defect
        # class as the manifest read v0.1.25 introduced and v0.1.26
        # removed. Doing it once per reconciliation cycle, off-loop, is
        # both correct and far less work.
        # v0.3.0 (W0/ARC-05): score the paired comparison rows against the
        # same station observations, in the same executor job.
        self._reconcile_blend_comparison(now, candidates_by_measurement)

        self.temperature_mae = self._compute_temperature_mae()
        self.learning_progress = self._compute_learning_progress()
        self.blend_comparison = self._compute_blend_comparison_report()

        self.last_reconciled_count = reconciled_count
        _LOGGER.debug(
            "Model A learning: reconciled %d of %d pending forecast snapshots "
            "(%d newly skipped, %d still pending for retry)",
            reconciled_count,
            len(pending_rows),
            len(skipped_ids),
            len(pending_rows) - reconciled_count - len(skipped_ids),
        )
        return now


class ModelBCoordinator(DataUpdateCoordinator):
    """Scores Model B every 5-10 minutes off the local station stream plus
    the live CombiPrecip radar points, and fires the cross-model trigger
    (INCA originally, now: force a fresh meteoblue/Meteonomiqs read) on an
    upward probability crossing. See models/model_b.py and DEVELOPER.md.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        db: SwissWeatherDB,
        station_coordinator: StationCoordinator,
        combiprecip_coordinator: CombiPrecipCoordinator,
        meteoblue_coordinator: MeteoblueCoordinator,
        meteonomiqs_coordinator: MeteonomiqsCoordinator,
        *,
        blend_coordinator: Any = None,
        diagnostics: Any = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name="swissweather_fusion_model_b",
            update_interval=MODEL_B_SCORING_INTERVAL,
        )
        self._db = db
        self._station_coordinator = station_coordinator
        self._combiprecip_coordinator = combiprecip_coordinator
        self._meteoblue_coordinator = meteoblue_coordinator
        self._meteonomiqs_coordinator = meteonomiqs_coordinator
        # v0.2.5 (SWF-025-001): source of fused CAPE / convective
        # inhibition for the current hour. Optional so this coordinator
        # stays independently constructible; without it Model B simply
        # has no instability input, exactly as before v0.2.5.
        self._blend_coordinator = blend_coordinator
        # v0.1.26: this coordinator had no diagnostics recorder at all.
        # P2-09's future-dated-sample fix referenced self._diagnostics
        # anyway, which would have raised AttributeError on the first
        # scoring cycle that encountered a future-dated row. Added as an
        # optional keyword so the attribute always exists, defaulting to
        # None exactly like every other coordinator here.
        self._diagnostics = diagnostics
        self._previous_probability = 0.0
        self.current_probability = 0.0
        # v0.1.23 fix (L-09): _previous_probability above is still
        # initialized to 0.0 here — that part is unchanged. What's new is
        # _async_load_persisted_state_if_needed() below, called once at
        # the top of the first post-(re)start scoring cycle, which
        # overlays the last-persisted probability if one exists. Without
        # this, a restart happening while a storm probability was already
        # elevated above the crossing threshold would reset
        # _previous_probability to 0.0, and the very next fresh score
        # (also elevated) would look like a brand-new upward crossing —
        # firing an unwarranted bonus call for a "crossing" that never
        # actually happened, just a restart.
        self._state_loaded_from_db = False
        # v0.3.6: see _SingleFlight and _async_update_data.
        self._flight = _SingleFlight("model_b")

    async def _async_load_persisted_state_if_needed(self) -> None:
        if self._state_loaded_from_db:
            return
        persisted = await self.hass.async_add_executor_job(
            self._db.get_model_b_previous_probability
        )
        if persisted is not None:
            self._previous_probability = persisted
        self._state_loaded_from_db = True

    async def _async_update_data(self) -> float:
        # v0.1.14: same defense-in-depth backstop as every other
        # coordinator now has. Generous (90s) since this method can also
        # trigger meteoblue/Meteonomiqs bonus calls (each already
        # independently timed-out, but bounding the whole cycle here too
        # is cheap insurance).
        #
        # v0.3.6: the cycle runs as one shielded task. A timeout reports
        # the slow cycle but no longer abandons it between steps — which
        # left the executor thread running anyway, and could stop after
        # the probability was computed but before it was persisted. While
        # it is still finishing, the next cycle keeps the last score
        # instead of starting a second one.
        if self._flight.busy:
            if self.data is None:
                raise UpdateFailed("Model B: previous scoring still running")
            _LOGGER.warning(
                "Model B cycle skipped: the previous scoring is still running"
            )
            return self.data
        future = self._flight.start(self._async_scoring_cycle())
        try:
            return await self._flight.wait(future, 90)
        except TimeoutError as err:
            raise UpdateFailed(
                "Model B scoring exceeded 90 s; it continues in the background"
            ) from err

    async def _async_scoring_cycle(self) -> float:
        await self._async_load_persisted_state_if_needed()
        return await self._async_update_data_inner()

    async def _async_update_data_inner(self) -> float:
        rows = await self.hass.async_add_executor_job(
            self._db.get_station_observations_since,
            (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
        )
        now = datetime.now(timezone.utc)
        # v0.1.24 fix (P2-09): get_station_observations_since bounds only
        # the LOWER time edge, so nothing rejected a sample stamped in the
        # future — from clock skew, or a restored/replayed state. A
        # future-dated row becomes the window endpoint and silently
        # distorts every tendency delta.
        samples = []
        future_dated = 0
        for r in rows:
            try:
                ts = datetime.fromisoformat(r["ts"])
            except (TypeError, ValueError):
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            if ts > now:
                future_dated += 1
                continue
            samples.append(
                model_b.StationSample(
                    ts_epoch_seconds=ts.timestamp(),
                    temperature=r["temperature"],
                    humidity=r["humidity"],
                    pressure=r["pressure"],
                )
            )
        if future_dated and self._diagnostics is not None:
            self._diagnostics.record(
                source="model_b", event_type="data_quality",
                detail=f"{future_dated} future-dated station sample(s) ignored",
            )

        radar_values = self._combiprecip_coordinator.data or []
        # v0.1.24 fix (P1-13 / P1-16): valid_at and quality are now
        # threaded through. valid_at was captured from the HDF5 file's own
        # scan-time metadata into RadarPixelValue and then DROPPED right
        # here, which is what left the freshness of a radar reading
        # unknowable downstream.
        radar_points = tuple(
            model_b.RadarPointReading(
                label=v.label,
                precip_accum_mm_1h=v.precip_accum_mm_1h,
                valid_at=v.valid_at,
                quality=v.quality,
            )
            for v in radar_values
        )

        # v0.2.5 (SWF-025-001): instability for the current hour, taken
        # from the blend's own fused output rather than any single model.
        blend_current = {}
        blend_coordinator = self._blend_coordinator
        if blend_coordinator is not None and blend_coordinator.data:
            blend_current = blend_coordinator.data.get("current", {}) or {}

        features = model_b.compute_tendency_features(
            samples=samples,
            now_epoch_seconds=time.time(),
            radar_points=radar_points,
            cape=blend_current.get("cape"),
            convective_inhibition=blend_current.get("convective_inhibition"),
        )
        base_probability = model_b.score_v0_graduated(features, now=now)
        probability = base_probability

        # v0.1.24 fix (P2-05): initialised unconditionally. These were
        # previously defined only inside the `if decision.should_trigger:`
        # block below, so referencing them in the richer prediction
        # payload — which this release does — would raise NameError on
        # every non-triggering cycle, i.e. almost all of them.
        got_meteonomiqs = False
        risk_values: list[int] = []

        decision = model_b.evaluate_cross_model_trigger(
            previous_probability=self._previous_probability,
            current_probability=probability,
            threshold=STORM_PREDICTION_UPPER_CROSSING_THRESHOLD,
        )
        if decision.should_trigger:
            _LOGGER.info(
                "Model B cross-model trigger fired (probability %.2f) — "
                "requesting bonus meteoblue + Meteonomiqs calls",
                probability,
            )
            # v0.1.15 fix: these bonus calls used to be unguarded — a
            # transient failure in either (a timeout, a rate limit —
            # plausible exactly during a real storm scenario when these
            # APIs may be under more load) would raise all the way out of
            # this method, meaning the freshly computed probability above
            # was never saved to current_probability at all. Confirmed by
            # an independent review as a real bug in the specific feature
            # (storm-onset detection for blinds automation) this project
            # was built for — exactly the moment reliability matters most.
            # Now isolated: a bonus-call failure is logged but never
            # prevents the base scoring result from being persisted and
            # exposed below.
            try:
                await self._meteoblue_coordinator.async_request_bonus_call()
                got_meteonomiqs = await self._meteonomiqs_coordinator.async_request_bonus_call()
                if got_meteonomiqs and self._meteonomiqs_coordinator.last_nowcast:
                    # v0.1.24 fix (P1-12): restrict to intervals that
                    # actually overlap the near-term window this score
                    # claims to describe. Previously every interval the
                    # nowcast returned was folded into max(risk_values)
                    # regardless of how far out it was, so a high-risk
                    # interval hours away could raise a score presented
                    # as "storm within ~30 minutes".
                    #
                    # An OVERLAP test, not "starts after now": an
                    # interval that began slightly before now and is
                    # still running is the single most relevant one, and
                    # a start-time filter would exclude exactly that.
                    target_cutoff = now + METEONOMIQS_NOWCAST_TARGET_WINDOW
                    risk_values = [
                        item.precip_risk_value
                        for item in self._meteonomiqs_coordinator.last_nowcast.items
                        if item.precip_risk_value is not None
                        and item.to_ts > now
                        and item.from_ts < target_cutoff
                    ]
                    if risk_values:
                        probability = model_b.refine_with_meteonomiqs(
                            base_probability=probability,
                            meteonomiqs_risk_value=max(risk_values),
                        )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "Cross-model trigger's bonus calls failed (base "
                    "probability %.2f is still saved normally): %s",
                    base_probability,
                    err,
                )

        # v0.1.15 fix: this used to persist the pre-refinement probability
        # (computed before the trigger/refinement block above), while
        # current_probability below got the post-refinement value — the
        # same storm event could show two different numbers depending on
        # whether you looked at history or the live sensor. Now persists
        # after refinement, and stores both values explicitly so the
        # refinement's effect (when it fires) stays visible in history
        # rather than being silently overwritten.
        # v0.1.24 fix (P2-05): the persisted feature blob captured only 2
        # of the 9 tendency deltas, and reduced each radar point to
        # {label: value} — no timestamp, no quality. That is not enough
        # to reconstruct what score_v0_graduated actually saw for a
        # historical prediction, which is the table's only stated
        # purpose: it is the training set for Model B v1. A training
        # example you cannot reproduce the inputs for is not a training
        # example.
        await self.hass.async_add_executor_job(
            self._db.insert_storm_prediction,
            now.isoformat(),
            probability,
            {
                "delta_pressure_10min": features.delta_pressure_10min,
                "delta_pressure_30min": features.delta_pressure_30min,
                "delta_pressure_60min": features.delta_pressure_60min,
                "delta_humidity_10min": features.delta_humidity_10min,
                "delta_humidity_30min": features.delta_humidity_30min,
                "delta_humidity_60min": features.delta_humidity_60min,
                "delta_temperature_10min": features.delta_temperature_10min,
                "delta_temperature_30min": features.delta_temperature_30min,
                "delta_temperature_60min": features.delta_temperature_60min,
                "radar_points": [
                    {
                        "label": p.label,
                        "precip_accum_mm_1h": p.precip_accum_mm_1h,
                        "valid_at": p.valid_at.isoformat() if p.valid_at else None,
                        "quality": p.quality,
                    }
                    for p in radar_points
                ],
                "station_sample_count": len(samples),
                "got_meteonomiqs": got_meteonomiqs,
                "meteonomiqs_risk_values": risk_values,
                "base_probability": base_probability,
                "refined_probability": probability,
            },
        )

        # v0.1.24 fix (P0-02), CRITICAL: the CROSSING STATE is the
        # unrefined base probability; the DISPLAYED value stays refined.
        #
        # These used to be the same variable. _previous_probability was
        # set to the post-refinement value, but evaluate_cross_model_trigger
        # always compares it against the NEXT cycle's unrefined base
        # score. refine_with_meteonomiqs is a plain average that can pull
        # a value below threshold while the base signal stays genuinely
        # elevated — so the next cycle's fresh base score read as a newly
        # crossing above a stale, refined previous value, and the trigger
        # fired again. And again.
        #
        # This is not an edge case. With V0_TRIGGER_PROBABILITY = 0.65, a
        # 0.5 threshold, and refinement averaging against risk/9, ANY
        # Meteonomiqs risk value of 0-3 (ordinary weather) drops the
        # stored value to 0.33-0.49 — below threshold — guaranteeing a
        # spurious re-trigger on the next cycle, every 5 minutes, for the
        # whole duration of any sustained signal. Quota survived on the
        # daily bonus caps; storm_predictions filled with duplicate
        # pseudo-events for a single storm, which is precisely the data
        # Model B v1 is meant to learn from.
        #
        # current_probability stays refined for display and history, for
        # the reason the original v0.1.15 fix gave: the same storm event
        # should not show two different numbers depending on whether you
        # look at the live sensor or the stored history.
        self._previous_probability = base_probability
        self.current_probability = probability
        # v0.1.23 fix (L-09): persist immediately, not just in memory —
        # this is what lets the load above survive a restart happening
        # at any point, not just neatly between scoring cycles.
        await self.hass.async_add_executor_job(
            self._db.set_model_b_previous_probability, base_probability
        )
        return probability


class RetentionCoordinator(DataUpdateCoordinator):
    """v0.1.23 fix (L-10): the only caller of SwissWeatherDB.purge_older_than().

    purge_older_than() itself was already correctly implemented — the
    external ICS audit's finding was that nothing in production ever
    called it, so the configured purge_days retention setting had no
    operational effect at all and high-volume tables (forecast_snapshots
    especially) could grow without bound.

    Runs on its own slow schedule (RETENTION_CHECK_INTERVAL, default
    24h) independent of every other coordinator's polling cadence —
    retention is a housekeeping concern, not a data-freshness one, so
    there's no reason to tie it to any provider's poll interval.
    purge_days = 0 means "keep forever" (per const.py's CONF_PURGE_DAYS
    docstring); this coordinator simply no-ops in that case rather than
    computing a meaningless cutoff.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        db: SwissWeatherDB,
        *,
        purge_days: int,
        retention_lock: Optional[asyncio.Lock] = None,
        diagnostics: Any = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name="swissweather_fusion_retention",
            update_interval=RETENTION_CHECK_INTERVAL,
        )
        self._db = db
        self._purge_days = purge_days
        self._diagnostics = diagnostics
        # v0.1.24 fix (P2-03 / P2-04): ONE lock, shared with the other
        # coordinator that writes the same tables.
        #
        # Every SwissWeatherDB method takes self._lock individually, but
        # reconciliation's logical read-modify-write spans several
        # separate locked calls, and RetentionCoordinator can delete rows
        # in between them. Per-statement locking does not make a
        # multi-step read snapshot-consistent. A shared object rather
        # than two independent locks is the whole point — two
        # uncoordinated locks would serialize nothing against each other.
        #
        # Falls back to a private lock when none is injected, so each
        # coordinator remains independently constructible in tests.
        self._retention_lock = retention_lock or asyncio.Lock()
        # v0.2.1 (AR-02): cached for StorageSizeSensor. get_storage_stats()
        # has existed since v0.1.24 and nothing ever surfaced it, so
        # database growth was invisible until a disk filled. Computed here
        # because this coordinator already runs hourly in an executor job
        # and already owns the retention concern.
        self.storage_stats: Optional[dict[str, Any]] = None
        # v0.3.6: the one-time storage maintenance. See
        # SwissWeatherDB.run_storage_maintenance_step.
        self._maintenance_task: Optional[asyncio.Task] = None
        self.maintenance_state: Optional[str] = None

    # v0.3.6: the maintenance waits this long after setup before its first
    # step, so Home Assistant's own startup is never competing with it,
    # and pauses between steps so the other coordinators get the database
    # connection in between.
    MAINTENANCE_START_DELAY_SECONDS = 600.0
    MAINTENANCE_PAUSE_SECONDS = 0.5

    async def _async_update_data(self) -> Optional[dict[str, int]]:
        async with self._retention_lock:
            self.storage_stats = await self.hass.async_add_executor_job(
                self._db.get_storage_stats
            )

        # v0.3.6: until the one-time maintenance has finished, the purge
        # waits. Before idx_forecast_valid exists, finding the purgeable
        # rows means reading the whole table — the exact cost this release
        # removes. The maintenance runs the first purge itself when it
        # ends.
        self.maintenance_state = await self.hass.async_add_executor_job(
            self._db.storage_maintenance_state
        )
        if self.maintenance_state != "done":
            self._ensure_maintenance_running()
            return None
        return await self._async_purge()

    def _ensure_maintenance_running(self) -> None:
        if self._maintenance_task is not None and not self._maintenance_task.done():
            return
        coro = self._async_run_maintenance()
        create = getattr(self.hass, "async_create_background_task", None)
        if create is not None:
            self._maintenance_task = create(
                coro, "swissweather_fusion storage maintenance"
            )
        else:
            self._maintenance_task = asyncio.ensure_future(coro)

    async def _async_run_maintenance(self) -> None:
        """Run the one-time v0.3.6 storage maintenance to completion.

        Background task: never awaited by setup. Each step is one short
        executor job (see run_storage_maintenance_step). A failure stops
        the run with a warning; progress is stored, so the next daily
        retention cycle resumes where it stopped.
        """
        await asyncio.sleep(self.MAINTENANCE_START_DELAY_SECONDS)
        started = time.monotonic()
        deleted_total = 0
        _LOGGER.warning(
            "Storage maintenance (v0.3.6) starting: removing forecast rows "
            "that hold no value and rebuilding two indexes. Runs in small "
            "batches; forecasts and learning are not affected"
        )
        try:
            while True:
                result = await self.hass.async_add_executor_job(
                    self._db.run_storage_maintenance_step
                )
                deleted_total += result["deleted"]
                self.maintenance_state = result["state"]
                if result["state"] == "done":
                    break
                if result["state"].startswith("index_"):
                    _LOGGER.info(
                        "Storage maintenance: %d empty rows removed; next "
                        "step %s (one longer step)",
                        deleted_total, result["state"],
                    )
                await asyncio.sleep(self.MAINTENANCE_PAUSE_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - resumes on the next cycle
            _LOGGER.warning(
                "Storage maintenance stopped at %s (%r); it resumes on the "
                "next retention cycle",
                self.maintenance_state, err,
            )
            return
        _LOGGER.warning(
            "Storage maintenance (v0.3.6) finished in %d s: %d empty rows "
            "removed. The database file keeps its size until compacted; "
            "the freed space is reused for new data",
            int(time.monotonic() - started), deleted_total,
        )
        if self._diagnostics is not None:
            self._diagnostics.record(
                source="retention", event_type="storage_maintenance",
                detail=f"{deleted_total} empty forecast rows removed",
                extra={"deleted": deleted_total},
            )
        try:
            await self._async_purge()
            # Refresh the storage figures now rather than at the next
            # daily cycle, so the database size sensor shows the result.
            async with self._retention_lock:
                self.storage_stats = await self.hass.async_add_executor_job(
                    self._db.get_storage_stats
                )
        except Exception as err:  # noqa: BLE001 - the daily cycle retries
            _LOGGER.warning("Retention purge after maintenance failed: %r", err)
        update_listeners = getattr(self, "async_update_listeners", None)
        if update_listeners is not None:
            update_listeners()

    async def async_shutdown(self) -> None:
        """v0.3.6: stop the maintenance task with the coordinator."""
        task = self._maintenance_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        parent = getattr(super(), "async_shutdown", None)
        if parent is not None:
            await parent()

    async def _async_purge(self) -> Optional[dict[str, int]]:
        if self._purge_days <= 0:
            return None
        cutoff = (datetime.now(timezone.utc) - timedelta(days=self._purge_days)).isoformat()
        # v0.1.24 (P2-04): held for the whole purge so deletions cannot
        # land in the middle of a reconciliation batch's reads.
        async with self._retention_lock:
            deleted = await self.hass.async_add_executor_job(
                self._db.purge_older_than, cutoff
            )
        total_deleted = sum(deleted.values())
        if total_deleted > 0:
            # v0.4.0: a bulk deletion is what grows the write-ahead log;
            # merge and truncate it now rather than leave it at its peak.
            await self.hass.async_add_executor_job(self._db.checkpoint_truncate)
            _LOGGER.info(
                "Retention purge (cutoff %d days): deleted %s",
                self._purge_days,
                ", ".join(f"{table}={count}" for table, count in deleted.items() if count > 0),
            )
        if self._diagnostics is not None:
            self._diagnostics.record(
                source="retention", event_type="purge",
                detail=f"{total_deleted} rows deleted across high-volume tables",
                extra=deleted,
            )
        return deleted


class StormEventReconciliationCoordinator(DataUpdateCoordinator):
    """Confirms or rejects past storm predictions against what actually happened.

    **v0.1.24 fix (P2-08).** This is the first production caller of
    SwissWeatherDB.insert_storm_event(), which until now had none at all
    — verified by grep across the whole package. storm_events is the
    ground-truth table the entire Model B v0 -> v1 plan depends on, and
    nothing could ever put a row in it. The v1 upgrade path documented in
    DEVELOPER.md was therefore unreachable by construction, not merely
    "not done yet".

    **How a prediction is confirmed.** For any storm_predictions row
    whose follow-up window has fully elapsed, and whose probability was
    high enough to have actually made a claim, the real station and radar
    observations across that window are fetched and checked against Model
    B's OWN existing v0 thresholds — V0_PRESSURE_DROP_HPA_THRESHOLD and
    RADAR_PRECIP_ACCUM_MM_THRESHOLD.

    Reusing the live scorer's thresholds is deliberate. Inventing a
    second, independent definition of "a storm signature" here would mean
    the training labels described a different phenomenon from the one the
    model is trying to predict, which is a subtle way to produce a v1
    model that is confidently wrong. The honest caveat, carried in
    DEVELOPER.md: these thresholds are themselves an unvalidated v0
    heuristic, so what this table records is "the v0 signature was
    observed", not "a meteorologist would call this a storm". That is
    still enormously more useful than an empty table, and it is worth
    revisiting once real events accumulate.

    A confirmed prediction is promoted to a storm_events row with the
    ACTUALLY OBSERVED peak values, not the predicted ones — storing the
    prediction back as if it were ground truth would make the training
    set circular.

    Every checked prediction is marked reconciled whether or not it was
    confirmed, so nothing is ever re-checked. An unconfirmed prediction
    is a negative training example, not an unfinished job.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        db: SwissWeatherDB,
        *,
        diagnostics: Any = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name="swissweather_fusion_storm_reconciliation",
            update_interval=STORM_RECONCILIATION_INTERVAL,
        )
        self._db = db
        self._diagnostics = diagnostics
        self.last_confirmed_count: int = 0
        self.last_checked_count: int = 0

    async def _async_update_data(self) -> dict[str, int]:
        async with asyncio.timeout(120):
            return await self.hass.async_add_executor_job(self._reconcile_storm_events)

    def _reconcile_storm_events(self) -> dict[str, int]:
        """Synchronous — only ever called via the executor job above."""
        now = datetime.now(timezone.utc)
        # Only predictions whose outcome has had time to play out fully.
        cutoff = (now - STORM_FOLLOW_UP_WINDOW).isoformat()
        predictions = self._db.get_unreconciled_storm_predictions(
            cutoff, STORM_RECONCILIATION_MIN_PROBABILITY
        )
        if not predictions:
            self.last_checked_count = 0
            self.last_confirmed_count = 0
            return {"checked": 0, "confirmed": 0}

        checked_ids: list[int] = []
        confirmed = 0

        for prediction in predictions:
            try:
                predicted_at = datetime.fromisoformat(prediction["ts"])
            except (TypeError, ValueError):
                # Unparseable timestamp: mark it checked so it does not
                # jam the queue forever, but never promote it.
                checked_ids.append(prediction["id"])
                continue
            if predicted_at.tzinfo is None:
                predicted_at = predicted_at.replace(tzinfo=timezone.utc)
            window_end = predicted_at + STORM_FOLLOW_UP_WINDOW

            evidence = self._collect_evidence(predicted_at, window_end)
            checked_ids.append(prediction["id"])

            if evidence is None:
                continue

            peak_pressure_drop, peak_precip = evidence
            pressure_confirms = (
                peak_pressure_drop is not None
                and peak_pressure_drop >= V0_PRESSURE_DROP_HPA_THRESHOLD
            )
            radar_confirms = (
                peak_precip is not None
                and peak_precip >= RADAR_PRECIP_ACCUM_MM_THRESHOLD
            )
            if not (pressure_confirms or radar_confirms):
                continue

            self._db.insert_storm_event(
                predicted_at.isoformat(),
                window_end.isoformat(),
                peak_pressure_drop if peak_pressure_drop is not None else 0.0,
                0.0,
                peak_precip if peak_precip is not None else 0.0,
            )
            confirmed += 1

        self._db.mark_storm_predictions_reconciled(checked_ids)
        self.last_checked_count = len(checked_ids)
        self.last_confirmed_count = confirmed

        if self._diagnostics is not None and checked_ids:
            self._diagnostics.record(
                source="model_b", event_type="storm_reconciliation",
                detail=f"checked {len(checked_ids)}, confirmed {confirmed}",
            )
        _LOGGER.debug(
            "Storm reconciliation: checked %d prediction(s), confirmed %d",
            len(checked_ids),
            confirmed,
        )
        return {"checked": len(checked_ids), "confirmed": confirmed}

    def _collect_evidence(
        self, start: datetime, end: datetime
    ) -> Optional[tuple[Optional[float], Optional[float]]]:
        """Peak observed pressure drop (hPa) and peak radar accumulation (mm).

        Returns None when there is no usable observation at all across the
        window — an absence of evidence is not evidence of absence, and
        marking such a prediction "did not verify" would teach a future
        model that a real storm was a false alarm.
        """
        station_rows = self._db.get_station_observations_between(
            start.isoformat(), end.isoformat()
        )
        radar_rows = self._db.get_radar_observations_between(
            start.isoformat(), end.isoformat()
        )
        if not station_rows and not radar_rows:
            return None

        pressures = [r["pressure"] for r in station_rows if r["pressure"] is not None]
        peak_drop: Optional[float] = None
        if len(pressures) >= 2:
            # Largest fall from any earlier reading to any later one —
            # a running maximum, matching how the live scorer looks at a
            # drop across a window rather than only at its endpoints.
            running_max = pressures[0]
            peak_drop = 0.0
            for value in pressures[1:]:
                running_max = max(running_max, value)
                peak_drop = max(peak_drop, running_max - value)

        precips = [
            r["precip_accum_mm_1h"]
            for r in radar_rows
            if r["precip_accum_mm_1h"] is not None
        ]
        peak_precip = max(precips) if precips else None

        return peak_drop, peak_precip


class WetterAlarmCoordinator(DataUpdateCoordinator):
    """Official Swiss severe-weather warnings from Wetter-Alarm (GVB).

    **v0.2.6 (SWF-026-001).** The first external-authority signal in this
    project. Everything else Model B uses — station tendency, upwind
    radar, CAPE bands — is a heuristic this project invented and cannot
    validate. A Wetter-Alarm warning is a decision made by an
    organisation with lightning detection, full radar coverage and human
    oversight.

    **Why this is NOT folded into the storm onset score.**

    The storm score is `max(tendency, radar, convective)` — three
    invented heuristics, deliberately combined because they are three
    views of one question. Adding an official warning to that max() would
    be a category error and would destroy information in both directions:

    - A high score would no longer distinguish "our unvalidated
      heuristic fired" from "a meteorologist issued a warning". Those
      warrant completely different responses, and one number cannot
      express both.
    - The warning's own richness — hazard type, severity level, validity
      window, the issuing region, the advisory text — would collapse
      into a single float. A hail warning valid until 18:00 and a frost
      warning valid overnight are not interchangeable, and `max()` cannot
      tell them apart.

    So it is exposed as its own entity with its full payload intact. An
    automation wanting "official warning OR our heuristic" can express
    that trivially; recovering the distinction after a max() is
    impossible.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        latitude: float,
        longitude: float,
        *,
        language: str = "de",
        diagnostics: Any = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name="swissweather_fusion_wetteralarm",
            update_interval=WETTERALARM_POLL_INTERVAL,
        )
        self._latitude = latitude
        self._longitude = longitude
        self._language = language
        self._diagnostics = diagnostics
        self._client = WetterAlarmClient(async_get_clientsession(hass))
        self.health = SourceHealth()

        # Resolved lazily on first refresh: the POI index is a bundled
        # file and reading it is blocking I/O, which must not happen on
        # the event loop or during __init__.
        self.poi_id: Optional[int] = None
        self.poi_distance_km: Optional[float] = None
        self._poi_resolved = False
        # Deduplication: the endpoint returns the whole national list, so
        # an unchanged response is the normal case. The upstream project
        # re-parsed it every cycle regardless.
        self._last_payload_fingerprint: Optional[str] = None
        self.warning: WeatherWarning = WeatherWarning()
        # v0.2.6 audit (SWF-026-002): every concurrent warning, most
        # severe first. `warning` is the headline; this is the full set,
        # because a frost warning and a thunderstorm warning can be in
        # force at once and dropping either loses real information.
        self.warnings: list[WeatherWarning] = []
        # v0.2.7 (SWF-027-001): warnings published but not yet in force,
        # within WETTERALARM_LOOKAHEAD. `warning`/`warnings` above are
        # UNCHANGED in meaning — still "in force right now" — so nothing
        # depending on them behaves differently.
        self.upcoming_warnings: list[WeatherWarning] = []

    async def _async_resolve_poi(self) -> None:
        """Find the nearest catalogued town, once."""
        if self._poi_resolved:
            return
        # v0.2.6 audit (SWF-026-004): the SEARCH runs in the executor
        # too, not just the file read. Scanning 6,261 entries with a
        # haversine each takes ~3 ms — small, but it is pure CPU work on
        # the event loop for no reason, and this project has already
        # shipped one blocking-on-the-loop defect (v0.1.25's manifest
        # read). Both halves belong in the same job.
        def _resolve() -> Optional[tuple[int, float]]:
            return find_nearest_poi(
                self._latitude, self._longitude, load_poi_index()
            )

        try:
            nearest = await self.hass.async_add_executor_job(_resolve)
        except Exception as err:  # noqa: BLE001 - one feature, not setup
            # v0.2.6 audit (SWF-026-009): deliberately does NOT mark
            # resolution complete. The flag used to be set before this
            # try block, so a single transient failure — a slow disk, a
            # momentary I/O error during startup — permanently disabled
            # official warnings for the whole process lifetime, with no
            # retry until Home Assistant restarted. Failing permanently
            # on a transient error is the wrong default; the next poll
            # now tries again.
            _LOGGER.warning(
                "Could not load the Wetter-Alarm location index; will retry "
                "on the next poll: %s", err,
            )
            return

        # Resolution genuinely completed — mark it done so the index is
        # not re-read every poll. Out-of-coverage counts as resolved:
        # the answer will not change.
        self._poi_resolved = True
        if nearest is None:
            return
        poi_id, distance = nearest
        if distance > WETTERALARM_MAX_POI_DISTANCE_KM:
            _LOGGER.info(
                "Nearest Wetter-Alarm location is %.0f km away, beyond the "
                "%.0f km coverage limit — this service covers Switzerland "
                "only, so official warnings will not be available here.",
                distance, WETTERALARM_MAX_POI_DISTANCE_KM,
            )
            return
        self.poi_id = poi_id
        self.poi_distance_km = round(distance, 1)
        _LOGGER.debug(
            "Wetter-Alarm resolved to POI %s, %.1f km away", poi_id, distance
        )

    async def _async_update_data(self) -> WeatherWarning:
        await self._async_resolve_poi()
        if self.poi_id is None:
            return WeatherWarning()

        start = time.monotonic()
        try:
            async with asyncio.timeout(30):
                payload = await self._client.async_fetch_alarms()
        except Exception as err:  # noqa: BLE001
            kind = self.health.record_error(err)
            if self._diagnostics is not None:
                self._diagnostics.record(
                    source=SOURCE_WETTERALARM, event_type="poll_failure",
                    detail=str(err)[:200],
                )
            raise UpdateFailed(
                f"Wetter-Alarm fetch failed ({kind} error): {redact_error_text(str(err))}"
            ) from None

        # Dedup on the raw alarm list. Most polls return an unchanged
        # national list; re-deriving the same warning from it is wasted
        # work and produces misleading "updated" timestamps.
        fingerprint = repr(sorted(
            (a.get("id"), a.get("priority"), tuple(sorted(a.get("poi_ids") or [])))
            for a in (payload.get("meteo_alarms") or []) if isinstance(a, dict)
        ))
        changed = fingerprint != self._last_payload_fingerprint
        self._last_payload_fingerprint = fingerprint

        self.warnings = parse_all_alarms(payload, self.poi_id, self._language)
        self.warning = self.warnings[0] if self.warnings else WeatherWarning()
        # v0.2.7: same payload, wider window — no second fetch.
        self.upcoming_warnings = parse_all_alarms(
            payload, self.poi_id, self._language, lookahead=WETTERALARM_LOOKAHEAD
        )
        self.health.record_success(duration_ms=(time.monotonic() - start) * 1000)

        if changed and self._diagnostics is not None:
            self._diagnostics.record(
                source=SOURCE_WETTERALARM, event_type="poll_success",
                detail=(
                    f"active: {self.warning.title}"
                    if self.warning.is_active else "no active warning"
                ),
            )
        return self.warning


class ReferenceStationCoordinator(DataUpdateCoordinator):
    """Measured 10-minute weather from a MeteoSwiss SwissMetNet station.

    **v0.3.4.** For downstream consumers: measured global radiation,
    sunshine, the sky's longwave radiation (a direct sign of a cloud deck),
    air temperature and wind (panel-temperature model), and every other
    parameter the station reports.

    **Observation only.** Nothing here reaches the Class A learning or the
    blend; the user's own station remains the reference of the accuracy
    trial. Using this station as a second verification reference is a
    v0.4.0 decision, deliberately not taken mid-trial.

    **Station choice.** A configured SMN abbreviation is used as given.
    Otherwise the nearest stations (up to REFERENCE_STATION_CANDIDATES,
    within REFERENCE_STATION_MAX_DISTANCE_KM) are probed in distance order
    and the first whose 10-minute file carries global radiation is chosen
    — many SMN sites are precipitation-only, and a reference without
    radiation would not serve the consumer. The choice is made once and
    kept until reload; a failed resolution is retried on the next poll.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        latitude: float,
        longitude: float,
        *,
        station_abbr: Optional[str] = None,
        diagnostics: Any = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name="swissweather_fusion_reference_station",
            update_interval=REFERENCE_STATION_POLL_INTERVAL,
        )
        self._latitude = latitude
        self._longitude = longitude
        self._configured = (station_abbr or "").strip().upper() or None
        self._diagnostics = diagnostics
        self._client = smn.SmnClient(async_get_clientsession(hass))
        self.health = SourceHealth()
        self.station: Optional[dict[str, Any]] = None
        self._parameters: dict[str, smn.ParameterMeta] = {}
        self._parameters_fetched_at: Optional[datetime] = None
        self._last_measured_at: Optional[datetime] = None

    async def _async_resolve_station(self) -> Optional[str]:
        """Pick the station once. Returns the 'now' file text fetched while
        probing, so the first poll does not download it twice."""
        stations: list[smn.StationMeta] = []
        try:
            stations = smn.parse_stations(
                await self._client.async_fetch_text(smn.META_STATIONS_URL)
            )
        except Exception as err:  # noqa: BLE001 - metadata is optional for a configured station
            if self._configured is None:
                raise
            _LOGGER.debug("SMN station metadata unavailable: %s", err)

        if self._configured is not None:
            meta = next((s for s in stations if s.abbr == self._configured), None)
            self.station = self._station_dict(meta, self._configured, "configured")
            return None

        ranked = [
            (meta, dist) for meta, dist in smn.stations_by_distance(
                stations, self._latitude, self._longitude
            )
            if dist <= REFERENCE_STATION_MAX_DISTANCE_KM
        ][:REFERENCE_STATION_CANDIDATES]
        for meta, dist in ranked:
            try:
                text = await self._client.async_fetch_text(smn.now_url(meta.abbr))
            except Exception as err:  # noqa: BLE001 - try the next candidate
                _LOGGER.debug("SMN candidate %s not usable: %s", meta.abbr, err)
                continue
            if smn.header_has(text, smn.REQUIRED_PARAMETER):
                self.station = self._station_dict(meta, meta.abbr, "nearest with radiation")
                _LOGGER.info(
                    "Reference station: %s (%s), %.1f km away",
                    meta.name, meta.abbr, dist,
                )
                return text
        raise ValueError(
            "no MeteoSwiss station measuring global radiation within "
            f"{REFERENCE_STATION_MAX_DISTANCE_KM:.0f} km "
            f"({len(ranked)} candidate(s) checked)"
        )

    def _station_dict(
        self, meta: Optional[smn.StationMeta], abbr: str, selection: str
    ) -> dict[str, Any]:
        result: dict[str, Any] = {"abbr": abbr, "selection": selection}
        if meta is not None:
            result.update(
                name=meta.name,
                latitude=meta.latitude,
                longitude=meta.longitude,
                elevation_m=meta.elevation_m,
                distance_km=round(smn.distance_km(
                    self._latitude, self._longitude, meta.latitude, meta.longitude
                ), 1),
            )
        return result

    async def _async_refresh_parameters(self) -> None:
        now = datetime.now(timezone.utc)
        if (
            self._parameters_fetched_at is not None
            and now - self._parameters_fetched_at < REFERENCE_STATION_META_REFRESH
        ):
            return
        self._parameters_fetched_at = now  # also on failure: retry in a day, not every poll
        try:
            parsed = smn.parse_parameters(
                await self._client.async_fetch_text(smn.META_PARAMETERS_URL)
            )
        except Exception as err:  # noqa: BLE001 - descriptions are optional
            _LOGGER.debug("SMN parameter descriptions unavailable: %s", err)
            return
        if parsed:
            self._parameters = parsed

    async def _async_update_data(self) -> dict[str, Any]:
        start = time.monotonic()
        try:
            # Generous: resolution may probe several candidate stations.
            async with asyncio.timeout(120):
                text = None
                if self.station is None:
                    text = await self._async_resolve_station()
                if text is None:
                    text = await self._client.async_fetch_text(
                        smn.now_url(self.station["abbr"])
                    )
                observation = smn.parse_latest(text)
                if observation is None:
                    raise ValueError("10-minute file has no parsable record")
                # v0.3.5: every record of the last 6 hours from the same
                # download, for consumers that rebuild complete hours.
                records = smn.parse_records(text, REFERENCE_STATION_RECENT_WINDOW)
                await self._async_refresh_parameters()
        except Exception as err:  # noqa: BLE001
            kind = self.health.record_error(err)
            if self._diagnostics is not None:
                self._diagnostics.record(
                    source=SOURCE_REFERENCE_STATION, event_type="poll_failure",
                    detail=str(err)[:200],
                )
            raise UpdateFailed(
                f"MeteoSwiss reference station fetch failed ({kind} error): "
                f"{redact_error_text(str(err))}"
            ) from None

        self.health.record_success(duration_ms=(time.monotonic() - start) * 1000)
        if observation.measured_at != self._last_measured_at and self._diagnostics is not None:
            self._diagnostics.record(
                source=SOURCE_REFERENCE_STATION, event_type="poll_success",
                detail=f"{self.station['abbr']} {observation.measured_at.isoformat()}",
            )
        self._last_measured_at = observation.measured_at
        parameters = {
            name: {"description": meta.description, "unit": meta.unit}
            for name, meta in self._parameters.items()
            if name in observation.values
        }
        return {
            "station": dict(self.station),
            "measured_at": observation.measured_at.isoformat(),
            "values": observation.values,
            "parameters": parameters,
            "recent": [
                {"time": record.measured_at.isoformat(), "values": record.values}
                for record in records
            ],
        }
