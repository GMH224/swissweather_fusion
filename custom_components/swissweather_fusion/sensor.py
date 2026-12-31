"""Sensors — status, learning progress, forecast accuracy, per-source
telemetry, and Model B's live storm probability.

Explicitly required (per the build request this integration was written
for): sensors showing learning progress and forecast accuracy, not just
the final blended forecast. Those are last_learning_a / last_learning_b
and forecast_accuracy below.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
# v0.2.5: canonical home since the entity-category move; the
# helpers.entity alias is deprecated.
from homeassistant.const import EntityCategory
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
# v0.2.5: AddEntitiesCallback is superseded by the
# config-entry-specific callback type.
from homeassistant.helpers.entity_platform import (
    AddConfigEntryEntitiesCallback,
)
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    MIN_SAMPLES_TO_TRUST_BUCKET,
    ALL_FORECAST_SOURCES,
    DOMAIN,
    SOURCE_COMBIPRECIP,
    SOURCE_METEONOMIQS,
    SOURCE_WETTERALARM,
    SOURCE_HEALTH_OWNER,
    SOURCE_REFERENCE_STATION,
    REFERENCE_STATION_MAX_AGE,
    SOURCE_SRF,
)
from .device import build_device_info
from .health import SourceHealth
from .storage.db import SwissWeatherDB

# v0.2.6 audit (SWF-026-005): wetteralarm included. Its coordinator
# creates a SourceHealth like every other source, but omitting it here
# meant that health was recorded and never surfaced — no last-success
# sensor, no contribution to the degraded/status entities. A source that
# can fail silently is one whose failures are discovered late.
ALL_TELEMETRY_SOURCES = ALL_FORECAST_SOURCES + (
    SOURCE_COMBIPRECIP, SOURCE_METEONOMIQS, SOURCE_WETTERALARM,
    # v0.3.4: MeteoSwiss reference station (observations, not a forecast)
    SOURCE_REFERENCE_STATION,
)


def _get_health(runtime: dict[str, Any], source: str) -> Optional[SourceHealth]:
    """Maps a source name to its SourceHealth, regardless of which
    coordinator owns it. CH1/CH2/ICON-D2 share one coordinator (all three
    are Open-Meteo) but get independent health entries within it, since
    one model can fail while the others succeed.

    v0.3.3 (backlog item 20): driven by const.SOURCE_HEALTH_OWNER instead
    of a hand-written if-chain. The chain had no Wetter-Alarm branch, so
    its four telemetry sensors fell through to None — permanently
    "unknown" / 0 — while the coordinator itself worked.
    """
    owner = SOURCE_HEALTH_OWNER.get(source)
    coordinator = runtime.get(owner) if owner else None
    health = getattr(coordinator, "health", None) if coordinator is not None else None
    if isinstance(health, dict):
        return health.get(source)
    return health


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    runtime = hass.data[DOMAIN][entry.entry_id]
    db: SwissWeatherDB = runtime["db"]

    entities: list[SensorEntity] = [
        StatusSensor(entry, runtime),
        ForecastAccuracySensor(entry, runtime),
        ActiveSourcesSensor(entry, db, runtime),
        LastLearningASensor(entry, runtime),
        LastLearningBSensor(entry, db),
        StormOnsetProbabilitySensor(entry, runtime),
        StorageSizeSensor(entry, runtime),
        PressureReferenceDeltaSensor(entry, runtime),
        BlendAccuracySensor(entry, runtime),
        BestSourceAccuracySensor(entry, runtime),
        LearningProgressSensor(entry, runtime),
        BlendComparisonSensor(entry, runtime),
        TrustedBucketCountSensor(entry, runtime),
        # v0.2.5: the new fused parameters, on the UI as primary entities.
        BlendedValueSensor(entry, runtime, "cape", "Convective energy (CAPE)",
                           "J/kg", icon="mdi:flash-outline"),
        BlendedValueSensor(entry, runtime, "convective_inhibition",
                           "Convective inhibition", "J/kg", icon="mdi:lock-outline"),
        BlendedValueSensor(entry, runtime, "freezing_level_height",
                           "Freezing level", "m", icon="mdi:snowflake-thermometer"),
        BlendedValueSensor(entry, runtime, "snowfall_height", "Snowfall level",
                           "m", icon="mdi:snowflake"),
        BlendedValueSensor(entry, runtime, "cloud_base", "Cloud base", "m",
                           icon="mdi:cloud-outline"),
        BlendedValueSensor(entry, runtime, "predictability",
                           "Forecast confidence (meteoblue)", "%",
                           icon="mdi:check-decagram-outline", diagnostic=True),
        # v0.3.3: fused since v0.2.0, never exposed until now.
        BlendedValueSensor(entry, runtime, "snow_depth", "Snow depth", "m",
                           icon="mdi:snowflake-variant"),
        # v0.3.3: location-level solar radiation for downstream consumers.
        *(SolarIrradianceSensor(entry, runtime, key) for key in SOLAR_SENSOR_KEYS),
        SrfIrradianceSensor(entry, runtime),
        # v0.3.4: measured data from the MeteoSwiss reference station.
        ReferenceStationSensor(entry, runtime),
        *(ReferenceValueSensor(entry, runtime, spec) for spec in REFERENCE_VALUE_SENSORS),
        ConvectiveRiskSensor(entry, runtime),
        OfficialWarningSensor(entry, runtime),
    ]
    for source in ALL_FORECAST_SOURCES:
        entities.append(ExpertWeightSensor(entry, runtime, source))
    for source in ALL_TELEMETRY_SOURCES:
        entities.append(LastSuccessSensor(entry, runtime, source))
        entities.append(LastPollDurationSensor(entry, runtime, source))
        entities.append(LastDataErrorSensor(entry, runtime, source))
        entities.append(ConsecutiveFailuresSensor(entry, runtime, source))
    # Only SRF has a credential that can expire/be revoked — the other
    # sources are either keyless (Open-Meteo) or key-based without an
    # OAuth exchange (meteoblue, Meteonomiqs), so an "auth error" isn't a
    # meaningful distinct category for them the way it is for SRF.
    entities.append(LastAuthErrorSensor(entry, runtime, SOURCE_SRF))

    async_add_entities(entities)


# v0.2.1 (SWF-P2-008): sources that legitimately run once a day must not
# be reported as unhealthy simply because they have not run yet.
#
# Meteonomiqs calls once daily and meteoblue three times daily. Under the
# v0.1.24 rule below, both counted as unhealthy from every restart until
# their next scheduled slot — so the integration reported "Degraded" for
# hours at a time with nothing actually wrong, which is precisely the
# way a health indicator becomes ignored.
#
# Grace periods are generous multiples of each source's real cadence:
# long enough that a genuine outage still surfaces, short enough that it
# surfaces the same day.
NEVER_SUCCEEDED_GRACE = {
    "meteonomiqs": timedelta(hours=26),   # once daily, gated on local noon
    "meteoblue": timedelta(hours=26),     # three scheduled slots per day
    "combiprecip": timedelta(minutes=30),
    "srf": timedelta(hours=3),
}
DEFAULT_NEVER_SUCCEEDED_GRACE = timedelta(hours=1)


def is_source_healthy(health: Any, source: Optional[str] = None) -> bool:
    """Whether a source is genuinely working, as opposed to untried.

    **v0.1.24 fix (P2-11 / IND-03).** Health was derived from
    `consecutive_failures == 0` alone — equally true of a source that has
    never been polled, since zero is the attribute's initial value. A
    cold start therefore reported every source active before a single
    successful fetch.

    **v0.2.1 refinement (SWF-P2-008).** Requiring `last_success_time` was
    right for a source polling every five minutes and wrong for one that
    runs daily by design. A never-succeeded source is now treated as
    *pending* rather than failed until its grace period elapses; after
    that it is unhealthy, so a genuinely dead source still surfaces.

    `source` is optional so existing callers keep working; without it the
    default grace applies.
    """
    if health is None:
        return False
    if health.consecutive_failures > 0:
        return False
    if health.last_success_time is not None:
        return True

    # Never succeeded: healthy only while still within its grace window.
    started = getattr(health, "created_at", None)
    if started is None:
        # No start time recorded — fall back to the strict v0.1.24 rule
        # rather than assuming health we cannot evidence.
        return False
    grace = NEVER_SUCCEEDED_GRACE.get(source or "", DEFAULT_NEVER_SUCCEEDED_GRACE)
    return (datetime.now(timezone.utc) - started) < grace


class _BaseSensor(SensorEntity):
    _attr_has_entity_name = True

    def __init__(self, entry: ConfigEntry, unique_suffix: str, name: str) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_{unique_suffix}"
        self._attr_name = name
        self._attr_device_info = build_device_info(entry)


class StatusSensor(_BaseSensor):
    """Active / Degraded / Error, now backed by real per-source health
    state rather than a single coordinator's generic exception flag.
    """

    def __init__(self, entry: ConfigEntry, runtime: dict[str, Any]) -> None:
        super().__init__(entry, "status", "Status")
        self._runtime = runtime

    @property
    def native_value(self) -> str:
        # v0.1.24 (IND-03): "no failures yet" is not the same as
        # "working" — see is_source_healthy.
        failure_counts = [
            0 if is_source_healthy(_get_health(self._runtime, src), src) else 1
            for src in ALL_TELEMETRY_SOURCES
            if _get_health(self._runtime, src) is not None
        ]
        if not failure_counts:
            return "Active"
        if all(count > 0 for count in failure_counts):
            return "Error"  # every source currently failing — likely a
                             # network-level problem, not one bad credential
        if any(count > 0 for count in failure_counts):
            return "Degraded"  # binary_sensor.*_degraded carries this same
                                # signal; kept here too so a dashboard card
                                # doesn't need to reference two entities
        return "Active"


class ForecastAccuracySensor(_BaseSensor):
    """Learned mean absolute temperature error across all buckets.

    **v0.1.28 fix (SWF-P1-007).** This sensor was blank for four
    releases, in two different ways, and the second was worse than the
    first.

    Through v0.1.23 it returned None by design — an honest, documented
    stub. v0.1.24's P3-02 fix set out to implement it from
    `bucket_stats.ema_abs_error`, which is real, durable, continuously
    updated data. But it iterated `get_all_bucket_stats()` — a list of
    sqlite3.Row — as though it were a dict, raising AttributeError on
    every single call, and wrapped that in a blanket
    `except Exception: return None`. The result looked implemented and
    behaved like a stub. Its own test asserted None-when-nothing-learned,
    which is indistinguishable from None-because-it-crashed, so the test
    passed against permanently broken code.

    It also queried SQLite from a property, which Home Assistant polls on
    the event loop.

    Both are fixed by moving the computation into
    ModelALearningCoordinator, which already reads bucket_stats inside an
    executor job every 20 minutes. This entity now just reads the cached
    result — no database access, no blanket except, and a genuine number
    to display.
    """

    _attr_native_unit_of_measurement = "°C"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, entry: ConfigEntry, runtime: dict[str, Any]) -> None:
        # Entity key and unique_id deliberately unchanged, so existing
        # installations keep their entity_id and history.
        super().__init__(
            entry, "forecast_accuracy", "Forecast accuracy (learned temperature MAE)"
        )
        self._runtime = runtime

    @property
    def _mae(self) -> Optional[dict[str, Any]]:
        coordinator = self._runtime.get("learning_coordinator")
        return getattr(coordinator, "temperature_mae", None) if coordinator else None

    @property
    def native_value(self) -> Optional[float]:
        mae = self._mae
        return mae["value"] if mae else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The methodology is disclosed on the entity itself, so anyone
        reading this number in the UI can see what it actually measures
        (v0.1.24, P3-02)."""
        mae = self._mae
        return {
            "methodology": (
                "sample-count-weighted mean of bucket_stats.ema_abs_error "
                "across temperature buckets; an EMA of |forecast - observed|, "
                "not a fixed-window MAE"
            ),
            "temperature_bucket_count": mae["bucket_count"] if mae else 0,
            "total_sample_count": mae["sample_count"] if mae else 0,
            # v0.2.4 (SWF-024-001): the average error of the INPUTS,
            # per source, from bucket_stats.
            #
            # v0.3.0 (W0/ARC-05): `blend_beats_best_source` no longer
            # appears here. These two figures are aggregates over
            # different sample populations and cannot be compared with
            # each other — see the Blend comparison sensor, which grades
            # both on identical targets.
            "blend_mae": mae.get("blend_mae") if mae else None,
            "best_source": mae.get("best_source") if mae else None,
            "best_source_mae": mae.get("best_source_mae") if mae else None,
            "verdict_moved_to": "sensor.*_blend_comparison",
        }


class ActiveSourcesSensor(_BaseSensor):
    _attr_state_class = SensorStateClass.MEASUREMENT

    """Count of sources whose most recent poll succeeded — now genuinely
    computed from health state, not a hardcoded total.
    """

    def __init__(self, entry: ConfigEntry, db: SwissWeatherDB, runtime: dict[str, Any]) -> None:
        super().__init__(entry, "active_sources", "Active sources")
        self._db = db
        self._runtime = runtime

    @property
    def native_value(self) -> int:
        active = 0
        for source in ALL_TELEMETRY_SOURCES:
            # v0.1.24 fix (P2-11): a source that has never succeeded is
            # not active. See is_source_healthy.
            if is_source_healthy(_get_health(self._runtime, source), source):
                active += 1
        return active


class LastLearningASensor(_BaseSensor):
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    """When Model A's EMA buckets last updated. **Fixed in v0.1.7**: this
    was a permanent stub (always None) because nothing in production code
    actually ran the reconciliation step — see ModelALearningCoordinator
    in coordinator.py for the full story. Now reports that coordinator's
    last successful run, plus how many forecast snapshots it reconciled,
    as a real heartbeat for "is Model A actually learning" rather than an
    always-empty placeholder.
    """

    def __init__(self, entry: ConfigEntry, runtime: dict[str, Any]) -> None:
        super().__init__(entry, "last_learning_a", "Model A last learning update")
        self._runtime = runtime

    @property
    def native_value(self) -> Optional[datetime]:
        coordinator = self._runtime.get("learning_coordinator")
        if coordinator is None:
            return None
        return coordinator.data

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        coordinator = self._runtime.get("learning_coordinator")
        if coordinator is None:
            return {}
        return {"reconciled_last_run": getattr(coordinator, "last_reconciled_count", 0)}


class LastLearningBSensor(_BaseSensor):
    """Model B retrains on a much slower cycle than Model A (a full storm
    season for v1) — this reports when v1 was last (re)trained, distinct
    from the live scoring cadence.
    """

    # v0.1.24 fix (P3-01): hidden by default on new installations. An
    # entity that is permanently None looks broken, and this one is
    # permanently None BY DESIGN — Model B v0 is a fixed heuristic with
    # no training step at all.
    _attr_entity_registry_enabled_default = False
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry: ConfigEntry, db: SwissWeatherDB) -> None:
        # The entity key and unique_id ("last_learning_b") are
        # deliberately UNCHANGED. Renaming would orphan every existing
        # installation's entity_id, automations and history — a worse
        # outcome than the labelling problem being fixed. Only the
        # user-visible name and attributes change.
        super().__init__(
            entry,
            "last_learning_b",
            "Model B training status (not applicable — v0 uses fixed rules)",
        )
        self._db = db

    @property
    def native_value(self) -> Optional[datetime]:
        return None  # None until v1 training actually happens — v0 is a
                     # fixed rule, not something that "learns" per se

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "not_applicable": True,
            "reason": (
                "Model B v0 is a fixed threshold heuristic with no training "
                "step. This becomes meaningful only once a v1 classifier is "
                "trained on accumulated storm_events."
            ),
        }


class ExpertWeightSensor(CoordinatorEntity, _BaseSensor):
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    """One per Model A source — for debugging the live blend, per plan
    doc §7. Exposes the current-hour/season/short-lead-time weight as a
    representative snapshot rather than every bucket (which would be a lot
    of numbers for a single sensor state).

    **v0.1.14 fix**: this used to call self._db.get_bucket_stats()
    directly inside native_value — a plain property with no
    CoordinatorEntity backing, meaning HA's own polling called it directly
    on the event loop, completely bypassing the executor-job pattern used
    everywhere else in this project. An outside code review (checked
    directly against the actual source, not assumed) confirmed this was
    real. Now reads a cached value from ModelABlendCoordinator, which
    computes it during its own executor-job-wrapped refresh — no direct
    database access from this entity at all.
    """

    def __init__(self, entry: ConfigEntry, runtime: dict[str, Any], source: str) -> None:
        super().__init__(runtime["blend_coordinator"])
        _BaseSensor.__init__(self, entry, f"expert_weight_{source}", f"Expert weight: {source}")
        self._source = source

    @property
    def native_value(self) -> Optional[float]:
        data = self.coordinator.data
        if not data:
            return None
        return data.get("expert_weights", {}).get(self._source)


class StormOnsetProbabilitySensor(_BaseSensor):
    """Model B's live output — the "storm in ~30 minutes" indicator this
    integration was specifically extended for (blinds automation, etc).
    """

    _attr_native_unit_of_measurement = "%"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, entry: ConfigEntry, runtime: dict[str, Any]) -> None:
        # v0.1.24 fix (P2-06): renamed from "Storm onset probability".
        # Calling it a probability implies statistical calibration the v0
        # heuristic does not have — the score is max() of two
        # hand-authored signals, optionally averaged with an external
        # risk index. "Risk score" is what it actually is.
        #
        # The entity key and unique_id are deliberately unchanged, for
        # the same orphaning reason as LastLearningBSensor above.
        super().__init__(entry, "storm_onset_probability", "Storm onset risk score")
        self._runtime = runtime

    @property
    def native_value(self) -> Optional[float]:
        coordinator = self._runtime.get("model_b_coordinator")
        if coordinator is None:
            return None
        return round(coordinator.current_probability * 100, 1)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """v0.1.24 fix (P2-06 / P2-07): disclose the methodology on the
        entity itself — reachable from the UI, templates and the REST
        API — rather than only in a source comment that no user will
        ever read."""
        return {
            "is_calibrated_probability": False,
            "methodology": (
                "v0 heuristic: the higher of a station-tendency threshold "
                "score and a distance-graded radar score. When an "
                "independent Meteonomiqs nowcast is available it is blended "
                "50/50 — a weighting with no statistical basis beyond there "
                "being no measured reason to favour either source."
            ),
        }


class LastSuccessSensor(_BaseSensor):
    # v0.1.24 fix (IND-08): native_value returns a datetime, and Home
    # Assistant requires SensorDeviceClass.TIMESTAMP for that to be
    # stored and rendered as a timestamp rather than coerced to a string.
    # No entity in this integration declared a device class, a state
    # class or an entity category before this release.
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry: ConfigEntry, runtime: dict[str, Any], source: str) -> None:
        super().__init__(entry, f"{source}_last_success", f"{source}: last success")
        self._runtime = runtime
        self._source = source

    @property
    def native_value(self) -> Optional[datetime]:
        health = _get_health(self._runtime, self._source)
        return health.last_success_time if health else None


class LastPollDurationSensor(_BaseSensor):
    _attr_native_unit_of_measurement = "ms"
    # v0.1.24 (IND-08): MEASUREMENT is what makes this eligible for Home
    # Assistant's long-term statistics, so poll latency can actually be
    # charted over time rather than only inspected as a live value.
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry: ConfigEntry, runtime: dict[str, Any], source: str) -> None:
        super().__init__(entry, f"{source}_last_poll_duration", f"{source}: last poll duration")
        self._runtime = runtime
        self._source = source

    @property
    def native_value(self) -> Optional[float]:
        health = _get_health(self._runtime, self._source)
        return health.last_poll_duration_ms if health else None


class LastDataErrorSensor(_BaseSensor):
    """Data errors (malformed response, timeout, non-auth HTTP errors) —
    the graceful-degradation cooldown+retry case, distinct from an auth
    error which won't resolve on its own. See health.py.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry: ConfigEntry, runtime: dict[str, Any], source: str) -> None:
        super().__init__(entry, f"{source}_last_data_error", f"{source}: last data error")
        self._runtime = runtime
        self._source = source

    @property
    def native_value(self) -> Optional[str]:
        health = _get_health(self._runtime, self._source)
        return health.last_data_error if health else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        health = _get_health(self._runtime, self._source)
        if health is None or health.last_data_error_time is None:
            return {}
        return {"occurred_at": health.last_data_error_time.isoformat()}


class LastAuthErrorSensor(_BaseSensor):
    """The specific scenario this sensor exists for: an expired or revoked
    API credential. Distinct from LastDataErrorSensor precisely because
    the fix is different — re-enter credentials via the reauth flow, not
    wait for a retry that will just fail the same way again.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry: ConfigEntry, runtime: dict[str, Any], source: str) -> None:
        super().__init__(entry, f"{source}_last_auth_error", f"{source}: last auth error")
        self._runtime = runtime
        self._source = source

    @property
    def native_value(self) -> Optional[str]:
        health = _get_health(self._runtime, self._source)
        return health.last_auth_error if health else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        health = _get_health(self._runtime, self._source)
        if health is None or health.last_auth_error_time is None:
            return {}
        return {"occurred_at": health.last_auth_error_time.isoformat()}


class ConsecutiveFailuresSensor(_BaseSensor):
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry: ConfigEntry, runtime: dict[str, Any], source: str) -> None:
        super().__init__(entry, f"{source}_consecutive_failures", f"{source}: consecutive failures")
        self._runtime = runtime
        self._source = source

    @property
    def native_value(self) -> int:
        health = _get_health(self._runtime, self._source)
        return health.consecutive_failures if health else 0


class StorageSizeSensor(_BaseSensor):
    """Size of the learning database on disk.

    **v0.2.1 (architecture review AR-02).** `get_storage_stats()` has
    existed in the storage layer since v0.1.24 and nothing ever exposed
    it, so database growth was invisible until a disk filled.

    That mattered little at five fused variables. v0.2.0 took Open-Meteo
    from 5 to 18 hourly variables, roughly 3.4x the rows per run, so a
    measured 389 bytes/row puts a 90-day window near 6.5 GB. Growth is
    also effectively one-way within a deployment: purge_older_than() does
    not VACUUM, so SQLite reuses freed pages rather than returning them,
    and the file size stops rising but does not fall. Watching row counts
    alongside bytes is the only way to see a purge working.
    """

    _attr_native_unit_of_measurement = "MB"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry: ConfigEntry, runtime: dict[str, Any]) -> None:
        super().__init__(entry, "storage_size", "Database size")
        self._runtime = runtime

    @property
    def _stats(self) -> Optional[dict[str, Any]]:
        coordinator = self._runtime.get("retention_coordinator")
        return getattr(coordinator, "storage_stats", None) if coordinator else None

    @property
    def native_value(self) -> Optional[float]:
        stats = self._stats
        if not stats or stats.get("file_size_bytes") is None:
            return None
        return round(stats["file_size_bytes"] / 1_000_000, 1)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        stats = self._stats or {}
        attributes = {k: v for k, v in stats.items() if k.endswith("_rows")}
        # v0.3.6: progress of the one-time storage maintenance
        # ("delete_nulls:<id>", "index_valid", "index_learn_pending",
        # "done"), so it can be watched without reading the log.
        coordinator = self._runtime.get("retention_coordinator")
        state = getattr(coordinator, "maintenance_state", None)
        if state is not None:
            attributes["storage_maintenance"] = state
        return attributes


class PressureReferenceDeltaSensor(_BaseSensor):
    """Station pressure minus the provider consensus.

    **v0.2.3 (SWF-023-001).** A live installation ran for a day with its
    station pressure 65 hPa above every provider, because a
    sea-level-normalised reading was being reduced to sea level a second
    time. Nothing surfaced the disagreement; it was only noticed when the
    blended pressure had visibly drifted.

    The relationship was self-diagnosing the whole time and nothing was
    looking. This sensor is the looking.

    Near zero means the station and the models agree, so the datum
    configuration is right. A persistent offset of tens of hPa means the
    'pressure sensor already reports sea-level pressure' option is set
    incorrectly. A few hPa is normal — models are not perfect and neither
    is a domestic barometer.
    """

    _attr_native_unit_of_measurement = "hPa"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, entry: ConfigEntry, runtime: dict[str, Any]) -> None:
        super().__init__(entry, "pressure_reference_delta", "Pressure vs providers")
        self._runtime = runtime

    @property
    def native_value(self) -> Optional[float]:
        coordinator = self._runtime.get("station_coordinator")
        return getattr(coordinator, "pressure_reference_delta", None)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        from .const import STATION_PRESSURE_REFERENCE_TOLERANCE_HPA

        value = self.native_value
        return {
            "tolerance_hpa": STATION_PRESSURE_REFERENCE_TOLERANCE_HPA,
            "within_tolerance": (
                None if value is None
                else abs(value) <= STATION_PRESSURE_REFERENCE_TOLERANCE_HPA
            ),
            "interpretation": (
                "Station reading minus the median provider mean-sea-level "
                "pressure for the same hour. A few hPa is normal. A "
                "persistent offset of tens of hPa means the 'pressure sensor "
                "already reports sea-level pressure' option is set wrongly."
            ),
        }


class _LearningStatSensor(_BaseSensor):
    """Shared base for the learning-progress sensors.

    **v0.2.4 (SWF-024-005).** These exist because Home Assistant records
    long-term statistics for a sensor's STATE and never for its
    attributes. v0.2.4 first put blend_mae, best_source_mae and the
    sample counts on ForecastAccuracySensor as attributes — where the
    current value is visible but the TREND, which is the entire question
    being asked, cannot be charted.

    Putting each on its own state makes the story readable: learning
    progress climbs to a plateau, blend error falls and flattens, and the
    gap between blend and best-source is either positive or it is not.
    """

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self, entry: ConfigEntry, runtime: dict[str, Any], suffix: str, name: str
    ) -> None:
        super().__init__(entry, suffix, name)
        self._runtime = runtime

    @property
    def _mae(self) -> Optional[dict[str, Any]]:
        coordinator = self._runtime.get("learning_coordinator")
        return getattr(coordinator, "temperature_mae", None) if coordinator else None

    @property
    def _progress(self) -> Optional[dict[str, Any]]:
        coordinator = self._runtime.get("learning_coordinator")
        return getattr(coordinator, "learning_progress", None) if coordinator else None

    @property
    def _comparison(self) -> Optional[dict[str, Any]]:
        coordinator = self._runtime.get("learning_coordinator")
        return getattr(coordinator, "blend_comparison", None) if coordinator else None


class BlendComparisonSensor(_LearningStatSensor):
    """The paired blend-vs-best-source verdict (v0.3.0, W0 / ARC-05).

    **The state is a count, not a boolean**, because Home Assistant
    records long-term statistics for numeric states and this is the one
    number worth watching accumulate: how many (measurement, lead offset)
    cells the blend currently wins. The verdict itself, the per-cell
    table and every sample count live in the attributes.

    A count also degrades honestly. A boolean has no way to distinguish
    "the blend loses" from "nothing has been measured yet", and that
    exact ambiguity hid a broken accuracy sensor for four releases
    (SWF-P1-007). Zero cells won with `cells_with_verdict: 0` and
    `total_pairs: 0` reads as "not yet"; zero cells won with
    `cells_with_verdict: 12` reads as a finding.
    """

    _attr_native_unit_of_measurement = "cells"

    def __init__(self, entry: ConfigEntry, runtime: dict[str, Any]) -> None:
        super().__init__(
            entry, runtime, "blend_comparison", "Blend comparison (cells won)"
        )

    @property
    def native_value(self) -> Optional[int]:
        report = self._comparison
        if not report:
            return None
        return report.get("cells_blend_wins")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        report = self._comparison or {}
        return {
            "verdict": report.get("overall_blend_wins"),
            "cells_with_verdict": report.get("cells_with_verdict"),
            "total_pairs": report.get("total_pairs"),
            "window_start": report.get("window_start"),
            "window_end": report.get("window_end"),
            "min_samples_per_cell": report.get("min_samples_per_cell"),
            # The per-cell table. Deliberately included in full rather
            # than summarised: "the blend wins at 1h and loses at 48h" is
            # an actionable result and a single averaged boolean destroys
            # it. Twelve to eighteen small dicts is well within what an
            # attribute can carry.
            "cells": report.get("cells", []),
            "methodology": (
                "Per (measurement, lead offset): each source is compared "
                "with the blend ONLY on target hours where both produced a "
                "value, and the blend's MAE is recomputed on that source's "
                "own subset. margin = source MAE - blend MAE on identical "
                "targets; positive means the blend was closer. The verdict "
                "is against the strongest single source, not the average."
            ),
        }


class BlendAccuracySensor(_LearningStatSensor):
    """Mean absolute temperature error of the BLENDED output.

    This is the curve that should visibly bend downward over the first
    days and then flatten — unlike the per-provider average, which
    measures how noisy ICON inherently is and which no amount of learning
    can change.
    """

    _attr_native_unit_of_measurement = "°C"

    def __init__(self, entry: ConfigEntry, runtime: dict[str, Any]) -> None:
        super().__init__(entry, runtime, "blend_accuracy", "Blend accuracy (MAE)")

    @property
    def native_value(self) -> Optional[float]:
        mae = self._mae
        return mae.get("blend_mae") if mae else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "methodology": (
                "EMA of |blend forecast - observed| for temperature, from "
                "blend output recorded as a pseudo-source and reconciled "
                "like any provider."
            ),
            # v0.3.0 (W0/ARC-05): the old advice here was to chart this
            # against 'Best source accuracy' and read off a verdict. That
            # advice was wrong, and the two curves are not comparable:
            # this one is measured at six lead offsets none beyond 48h,
            # that one across every provider hour including the long
            # bucket. Comparing them favours the blend for reasons that
            # have nothing to do with skill.
            "not_comparable_with": "best_source_accuracy",
            "use_instead": "sensor.*_blend_comparison",
        }


class BestSourceAccuracySensor(_LearningStatSensor):
    """Mean absolute temperature error of the single best provider.

    The honest benchmark. If the blend cannot beat this, the learned bias
    correction is not worth its complexity — and that is worth seeing
    rather than assuming.
    """

    _attr_native_unit_of_measurement = "°C"

    def __init__(self, entry: ConfigEntry, runtime: dict[str, Any]) -> None:
        super().__init__(
            entry, runtime, "best_source_accuracy", "Best source accuracy (MAE)"
        )

    @property
    def native_value(self) -> Optional[float]:
        mae = self._mae
        return mae.get("best_source_mae") if mae else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        mae = self._mae or {}
        return {
            "best_source": mae.get("best_source"),
            "not_comparable_with": "blend_accuracy",
            "use_instead": "sensor.*_blend_comparison",
        }


class LearningProgressSensor(_LearningStatSensor):
    """Share of learned buckets that have enough samples to be trusted.

    Without this, a flat accuracy line is ambiguous: it could mean
    learning has converged, or that it never started. Below
    MIN_SAMPLES_TO_TRUST_BUCKET a bucket contributes at the cold-start
    weight and bias correction is doing nothing for it.

    Expect this to climb toward a plateau and stay there. v0.4.0: buckets
    are no longer keyed by season (const.SEASON_ALL), so there is no
    longer a step down on 1 Dec, 1 Mar, 1 Jun and 1 Sep.
    """

    _attr_native_unit_of_measurement = "%"

    def __init__(self, entry: ConfigEntry, runtime: dict[str, Any]) -> None:
        super().__init__(entry, runtime, "learning_progress", "Learning progress")

    @property
    def native_value(self) -> Optional[float]:
        progress = self._progress
        return progress.get("trusted_pct") if progress else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        progress = self._progress or {}
        return {
            "buckets_trusted": progress.get("buckets_trusted"),
            "buckets_total": progress.get("buckets_total"),
            "minimum_samples_to_trust": MIN_SAMPLES_TO_TRUST_BUCKET,
            "note": (
                "Percentage is of buckets that exist, not of the full key "
                "space — most of that space is unreachable (ICON-CH1 only "
                "forecasts 33 hours, so it can have no long-lead buckets)."
            ),
        }


class TrustedBucketCountSensor(_LearningStatSensor):
    """Absolute number of trusted buckets.

    Complements the percentage, which alone hides whether the
    denominator is sane — 100% of four buckets is not convergence.
    """

    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, entry: ConfigEntry, runtime: dict[str, Any]) -> None:
        super().__init__(entry, runtime, "trusted_buckets", "Trusted buckets")

    @property
    def native_value(self) -> Optional[int]:
        progress = self._progress
        return progress.get("buckets_trusted") if progress else None


class BlendedValueSensor(_BaseSensor):
    """A fused forecast parameter, surfaced as its own entity.

    **v0.2.5.** The parameters added in v0.2.0-v0.2.5 reach the weather
    entity's forecast, but several are not members of Home Assistant's
    Forecast contract and therefore cannot be rendered by any weather
    card — CAPE, convective inhibition, freezing level, snowfall level,
    cloud base and provider confidence among them.

    Giving each its own sensor is the mechanism the architecture review
    identified (AR-01) for exactly this case: standard fields flow
    through the weather entity, non-standard ones need entities. It also
    means each gets long-term statistics and can be charted.

    Reads the blend's already-computed current values — no database
    access from a property.
    """

    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        entry: ConfigEntry,
        runtime: dict[str, Any],
        measurement: str,
        name: str,
        unit: Optional[str],
        *,
        icon: Optional[str] = None,
        diagnostic: bool = False,
    ) -> None:
        super().__init__(entry, measurement, name)
        self._runtime = runtime
        self._measurement = measurement
        self._attr_native_unit_of_measurement = unit
        if icon:
            self._attr_icon = icon
        if diagnostic:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self) -> Optional[float]:
        coordinator = self._runtime.get("blend_coordinator")
        if coordinator is None or not coordinator.data:
            return None
        return (coordinator.data.get("current") or {}).get(self._measurement)


# v0.3.3: one sensor per fused radiation value. The GHI average sensor
# also carries the full hourly series (all six values) as an attribute.
SOLAR_SENSOR_KEYS = (
    "ghi", "dni", "dhi", "ghi_instant", "dni_instant", "dhi_instant",
)
_SOLAR_SENSOR_NAMES = {
    "ghi": "Solar irradiance GHI (hour average)",
    "dni": "Solar irradiance DNI (hour average)",
    "dhi": "Solar irradiance DHI (hour average)",
    "ghi_instant": "Solar irradiance GHI (instant)",
    "dni_instant": "Solar irradiance DNI (instant)",
    "dhi_instant": "Solar irradiance DHI (instant)",
}
_SOLAR_SERIES_SEMANTICS = (
    "One entry per hour, keyed by period_start (UTC). ghi/dni/dhi are "
    "averages over [period_start, period_end); *_instant values are at "
    "period_start. Location-level only: no panel tilt or azimuth is "
    "applied. Fused as a mean over models supplying a complete GHI/DNI/DHI "
    "triple from one model run (sources = how many); not bias-corrected."
)


class SolarIrradianceSensor(_BaseSensor):
    """One fused solar radiation value for the current hour.

    **v0.3.3.** For downstream consumers, which own panel geometry
    and computes tilted irradiance itself — adding or changing an array
    never touches this integration.

    Hour-average sensors report the average over the CURRENT hour (now to
    the next full hour); instant sensors report the value at the start of
    the current hour. Both read the same per-hour entry, so they never
    disagree about which hour "current" means.
    """

    _attr_device_class = SensorDeviceClass.IRRADIANCE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "W/m²"
    _attr_icon = "mdi:weather-sunny"
    # The hourly series is up to ~120 entries of 9 fields. Kept out of the
    # recorder: the database would store a fresh copy on every update.
    _unrecorded_attributes = frozenset({"hourly_forecast"})

    def __init__(self, entry: ConfigEntry, runtime: dict[str, Any], key: str) -> None:
        super().__init__(entry, f"solar_{key}", _SOLAR_SENSOR_NAMES[key])
        self._runtime = runtime
        self._key = key

    def _solar(self) -> dict[str, Any]:
        coordinator = self._runtime.get("blend_coordinator")
        if coordinator is None or not coordinator.data:
            return {}
        return coordinator.data.get("solar") or {}

    @property
    def native_value(self) -> Optional[float]:
        return (self._solar().get("current") or {}).get(self._key)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        solar = self._solar()
        current = solar.get("current") or {}
        instant = self._key.endswith("_instant")
        attrs: dict[str, Any] = {
            "basis": (
                "instant value at the start of the current hour" if instant
                else "average over the current hour"
            ),
            "period_start": current.get("period_start"),
            "period_end": current.get("period_end"),
            "sources": current.get("instant_sources" if instant else "sources"),
        }
        if self._key == "ghi":
            attrs["hourly_forecast"] = solar.get("hourly") or []
            attrs["semantics"] = _SOLAR_SERIES_SEMANTICS
        return attrs


class SrfIrradianceSensor(_BaseSensor):
    """SRF's own global irradiance — a separate, single-source value.

    **v0.3.3.** Not fused with the ICON radiation triple (SRF gives no
    direct/diffuse split). Its use is as an independent comparison: it is
    the only radiation source outside the ICON model family.
    """

    _attr_device_class = SensorDeviceClass.IRRADIANCE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "W/m²"
    _attr_icon = "mdi:weather-sunny-alert"
    _unrecorded_attributes = frozenset({"hourly_forecast"})

    def __init__(self, entry: ConfigEntry, runtime: dict[str, Any]) -> None:
        super().__init__(entry, "srf_irradiance", "SRF global irradiance")
        self._runtime = runtime

    def _srf(self) -> dict[str, Any]:
        coordinator = self._runtime.get("blend_coordinator")
        if coordinator is None or not coordinator.data:
            return {}
        return coordinator.data.get("srf_irradiance") or {}

    @property
    def native_value(self) -> Optional[float]:
        return self._srf().get("current")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "hourly_forecast": self._srf().get("hourly") or [],
            "semantics": (
                "Average global irradiance (W/m2) over [period_start, "
                "period_end), UTC - the same convention as the solar "
                "radiation series. SRF labels values at the END of their "
                "interval (measured against the Taenikon pyranometer, "
                "v0.3.4); the series is already keyed by period, do not "
                "shift it again. 1-hour periods in SRF's hourly window, "
                "3-hour periods beyond it. Not fused with the ICON "
                "GHI/DNI/DHI triple."
            ),
        }


def _reference_data(runtime: dict[str, Any]) -> dict[str, Any]:
    coordinator = runtime.get("reference_station_coordinator")
    if coordinator is None or not coordinator.data:
        return {}
    return coordinator.data


def _reference_age(data: dict[str, Any], now: Optional[datetime] = None) -> Optional[timedelta]:
    measured = data.get("measured_at")
    if not measured:
        return None
    try:
        when = datetime.fromisoformat(measured)
    except ValueError:
        return None
    return (now or datetime.now(timezone.utc)) - when


# v0.3.4: the key values of the reference station, as sensors with units
# and long-term statistics. Everything else the station reports is in the
# dataset sensor's attributes. (key, MeteoSwiss parameter, name, unit,
# device class, state class, icon)
REFERENCE_VALUE_SENSORS: tuple[tuple[str, str, str, str, Optional[str], Optional[str], str], ...] = (
    ("temperature", "tre200s0", "Reference station temperature", "°C",
     SensorDeviceClass.TEMPERATURE, SensorStateClass.MEASUREMENT, "mdi:thermometer"),
    ("humidity", "ure200s0", "Reference station humidity", "%",
     SensorDeviceClass.HUMIDITY, SensorStateClass.MEASUREMENT, "mdi:water-percent"),
    ("pressure", "pp0qffs0", "Reference station pressure (sea level)", "hPa",
     SensorDeviceClass.ATMOSPHERIC_PRESSURE, SensorStateClass.MEASUREMENT, "mdi:gauge"),
    ("global_radiation", "gre000z0", "Reference station global radiation", "W/m²",
     SensorDeviceClass.IRRADIANCE, SensorStateClass.MEASUREMENT, "mdi:white-balance-sunny"),
    ("sunshine", "sre000z0", "Reference station sunshine (10 min)", "min",
     SensorDeviceClass.DURATION, SensorStateClass.MEASUREMENT, "mdi:weather-sunny"),
    ("longwave_in", "oli000z0", "Reference station longwave radiation from the sky", "W/m²",
     SensorDeviceClass.IRRADIANCE, SensorStateClass.MEASUREMENT, "mdi:weather-cloudy"),
    ("wind_speed", "fkl010z0", "Reference station wind speed", "m/s",
     SensorDeviceClass.WIND_SPEED, SensorStateClass.MEASUREMENT, "mdi:weather-windy"),
    ("wind_gust", "fkl010z1", "Reference station wind gust", "m/s",
     SensorDeviceClass.WIND_SPEED, SensorStateClass.MEASUREMENT, "mdi:weather-windy-variant"),
    ("wind_direction", "dkl010z0", "Reference station wind direction", "°",
     None, None, "mdi:compass-outline"),
    ("precipitation", "rre150z0", "Reference station precipitation (10 min)", "mm",
     SensorDeviceClass.PRECIPITATION, SensorStateClass.MEASUREMENT, "mdi:weather-rainy"),
)


class ReferenceValueSensor(_BaseSensor):
    """One measured value of the MeteoSwiss reference station.

    **v0.3.4.** Unknown when the station's newest record is older than
    REFERENCE_STATION_MAX_AGE: an hour-old reading must not pose as "now".
    10-minute means and sums cover the 10 minutes ENDING at measured_at.
    """

    def __init__(self, entry: ConfigEntry, runtime: dict[str, Any], spec: tuple) -> None:
        key, parameter, name, unit, device_class, state_class, icon = spec
        super().__init__(entry, f"reference_station_{key}", name)
        self._runtime = runtime
        self._parameter = parameter
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = device_class
        self._attr_state_class = state_class
        self._attr_icon = icon

    @property
    def native_value(self) -> Optional[float]:
        data = _reference_data(self._runtime)
        age = _reference_age(data)
        if age is None or age > REFERENCE_STATION_MAX_AGE:
            return None
        return (data.get("values") or {}).get(self._parameter)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = _reference_data(self._runtime)
        station = data.get("station") or {}
        return {
            "measured_at": data.get("measured_at"),
            "station": station.get("abbr"),
            "meteoswiss_parameter": self._parameter,
        }


class ReferenceStationSensor(_BaseSensor):
    """The complete current dataset of the MeteoSwiss reference station.

    **v0.3.4.** State: time of the newest record. Attributes: every
    parameter the station reported in that record (MeteoSwiss short names),
    with English descriptions and units from MeteoSwiss's parameter list,
    plus the station's identity and distance. The dataset attributes are
    excluded from the recorder; the key values have their own sensors with
    history.

    **v0.3.5.** `recent_values`: every 10-minute record of the last six
    hours as MeteoSwiss published it, oldest first, each
    {"time": end of interval (UTC ISO), "values": {...}}. For a consumer that
    builds measured hours from it (e.g. 5 of 6 records): a
    poll every 10 minutes against a feed published with a varying delay
    sees only some records as "newest". Read from the station file on
    every poll, so it is complete again at the first update after a
    restart. Unrecorded: a working list, not history.
    """

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:radio-tower"
    _unrecorded_attributes = frozenset(
        {"values", "parameters", "station", "recent_values"}
    )

    def __init__(self, entry: ConfigEntry, runtime: dict[str, Any]) -> None:
        super().__init__(entry, "reference_station", "Reference station")
        self._runtime = runtime

    @property
    def native_value(self) -> Optional[datetime]:
        measured = _reference_data(self._runtime).get("measured_at")
        try:
            return datetime.fromisoformat(measured) if measured else None
        except ValueError:
            return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = _reference_data(self._runtime)
        age = _reference_age(data)
        return {
            "station": data.get("station") or {},
            "age_minutes": None if age is None else round(age.total_seconds() / 60, 1),
            "stale": None if age is None else age > REFERENCE_STATION_MAX_AGE,
            "values": data.get("values") or {},
            "parameters": data.get("parameters") or {},
            "recent_values": data.get("recent") or [],
            "semantics": (
                "MeteoSwiss SwissMetNet 10-minute data, UTC. Values are the "
                "station's newest record; 10-minute means and sums (names "
                "ending in z0/z1/z3) cover the 10 minutes ending at the "
                "sensor state, instantaneous values (s0) are taken at it. "
                "Empty fields are null, never filled from older records. "
                "recent_values: every record of the last 6 hours, oldest "
                "first, time = end of the 10-minute interval; a record "
                "MeteoSwiss has not published is absent, not filled. "
                "Source: MeteoSwiss."
            ),
        }


class ConvectiveRiskSensor(_BaseSensor):
    """Storm potential implied by instability alone.

    **v0.2.5 (SWF-025-001).** Separated from the headline storm score so
    the two lines of evidence stay legible. The storm score is the
    maximum of station tendency, upwind radar and this — meaning a high
    combined score could come from rain already arriving, or from an
    unstable atmosphere with nothing happening yet. Those call for
    different responses, and one number cannot express both.

    Reports 0 when the atmosphere is capped: high CAPE under strong
    convective inhibition is the classic false-alarm case, and a
    convective-risk reading that ignores the lid would cry wolf on every
    warm afternoon.
    """

    _attr_native_unit_of_measurement = "%"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:weather-lightning"

    def __init__(self, entry: ConfigEntry, runtime: dict[str, Any]) -> None:
        super().__init__(entry, "convective_risk", "Convective risk")
        self._runtime = runtime

    def _current(self) -> dict[str, Any]:
        coordinator = self._runtime.get("blend_coordinator")
        if coordinator is None or not coordinator.data:
            return {}
        return coordinator.data.get("current") or {}

    @property
    def native_value(self) -> Optional[float]:
        from .models.model_b import convective_probability

        current = self._current()
        cape = current.get("cape")
        if cape is None:
            return None
        return round(
            convective_probability(cape, current.get("convective_inhibition")) * 100, 1
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        from .const import CIN_STRONG_CAP_JKG

        current = self._current()
        cin = current.get("convective_inhibition")
        return {
            "cape": current.get("cape"),
            "convective_inhibition": cin,
            "capped": None if cin is None else cin <= CIN_STRONG_CAP_JKG,
            "is_calibrated_probability": False,
            "methodology": (
                "Conventional CAPE bands (300 / 1000 / 2500 J/kg), suppressed "
                "entirely when convective inhibition indicates a strong cap. "
                "Textbook thresholds, not tuned for this location — a v0 "
                "heuristic like the radar thresholds."
            ),
        }


# Keeps the attribute well under the recorder's 16 KB limit.
_MAX_UPCOMING_WARNINGS = 10


class OfficialWarningSensor(_BaseSensor):
    """The active official severe-weather warning, if any.

    **v0.2.6 (SWF-026-001).** Deliberately ONE entity carrying the whole
    warning, rather than either of the two obvious alternatives.

    *Not* folded into the storm onset score: that score is
    `max()` of three heuristics this project invented, and adding an
    authority's judgement to it would make a high reading ambiguous
    between "our unvalidated rule fired" and "a meteorologist issued a
    warning" — two things warranting different responses, which one
    number cannot express.

    *Not* split across eight sensors either (alarm id, valid-from,
    valid-to, priority, region, title, hint, signature), which is what
    the upstream project did. Seven of those are meaningless in
    isolation, none is something to automate on, and each would carry a
    separate availability and history of its own.

    Instead: **the state is the thing you automate on** — the severity
    level — and every other field is an attribute. Nothing the API
    returns is discarded, including the raw payload, so a field this
    integration does not yet interpret is still recoverable rather than
    lost at the boundary.
    """

    _attr_icon = "mdi:alert-decagram-outline"

    def __init__(self, entry: ConfigEntry, runtime: dict[str, Any]) -> None:
        super().__init__(entry, "official_warning", "Official weather warning")
        self._runtime = runtime
        self._attr_attribution = "Warnings by Wetter-Alarm (GVB)"

    @property
    def _warning(self) -> Any:
        coordinator = self._runtime.get("wetteralarm_coordinator")
        return getattr(coordinator, "warning", None) if coordinator else None

    @property
    def native_value(self) -> Optional[str]:
        """Severity level: none / yellow / orange / red.

        A text state rather than a number, because the levels are
        ordinal categories issued by an authority, not a measurement.
        Rendering them as 1/2/3 would invite arithmetic that means
        nothing — the gap between yellow and orange is not the gap
        between orange and red.
        """
        warning = self._warning
        if warning is None:
            return None
        return warning.level

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        warning = self._warning
        coordinator = self._runtime.get("wetteralarm_coordinator")
        attrs: dict[str, Any] = {
            "active": bool(warning and warning.is_active),
            "poi_id": getattr(coordinator, "poi_id", None),
            "poi_distance_km": getattr(coordinator, "poi_distance_km", None),
            "source": "Wetter-Alarm (Gebäudeversicherung Bern)",
            "relationship_to_storm_score": (
                "Independent of the storm onset risk score. That score is a "
                "heuristic this integration computes; this is a warning "
                "issued by an external authority. Deliberately not combined, "
                "so the two remain distinguishable."
            ),
        }

        # v0.2.6 audit (SWF-026-002): concurrent warnings surfaced in
        # full. The state carries the most severe; this carries all of
        # them, since a frost warning alongside a thunderstorm warning is
        # two distinct things to act on.
        all_warnings = getattr(coordinator, "warnings", None) or []
        if len(all_warnings) > 1:
            attrs["concurrent_warnings"] = [
                {
                    "title": w.title,
                    "level": w.level,
                    "priority": w.priority,
                    "valid_to": w.valid_to.isoformat() if w.valid_to else None,
                }
                for w in all_warnings
            ]
        attrs["warning_count"] = len(all_warnings)

        # v0.2.7 fix (SWF-027-001): the pre-warning case. A live
        # installation's dashboard showed "Gewittergefahr, gultig ab
        # 20:00" on Wetter-Alarm's own site at 15:35 CET, while this
        # sensor correctly reported "none" — is_current() deliberately
        # excludes a warning whose valid_from is still in the future
        # (that is what stops an EXPIRED warning showing as active,
        # SWF-026-003). Both behaviours are correct for what they
        # answer; the sensor just was not answering the question a
        # dashboard needs.
        #
        # The main state is UNCHANGED — still "in force right now", so
        # any automation gating on it (irrigation shutoff, closing
        # blinds) still waits for the real thing rather than firing on a
        # forecast. Computed before the early return below, so it
        # appears even when nothing is currently active.
        upcoming = getattr(coordinator, "upcoming_warnings", None) or []
        not_yet_active = [w for w in upcoming if w not in all_warnings]
        attrs["has_next_warning"] = bool(not_yet_active)
        attrs["upcoming_warning_count"] = len(not_yet_active)
        if not_yet_active:
            # Soonest first; on the same start the more severe one leads.
            not_yet_active.sort(
                key=lambda w: (
                    w.valid_from or datetime.max.replace(tzinfo=timezone.utc),
                    -(w.priority or 0),
                )
            )
            soonest = not_yet_active[0]
            # v0.4.2 (SWF-042-001): with no 6-hour limit any more, several
            # announced warnings at once are normal (frost tonight, storm
            # tomorrow). `next_warning_*` describes the soonest; this
            # lists all of them, so a severe one behind it is not hidden.
            attrs["upcoming_warnings"] = [
                {
                    "title": w.title,
                    "level": w.level,
                    "priority": w.priority,
                    "valid_from": w.valid_from.isoformat() if w.valid_from else None,
                    "valid_to": w.valid_to.isoformat() if w.valid_to else None,
                }
                for w in not_yet_active[:_MAX_UPCOMING_WARNINGS]
            ]
            # v0.2.8 fix (SWF-028-001): flattened to top-level attributes,
            # ALONGSIDE the nested dict rather than instead of it.
            #
            # A live installation's dashboard could not read
            # `next_warning.title` in a Lovelace markdown card: HA's
            # state_attr() returns a silent None for nested dict
            # attributes in some core versions — a documented upstream
            # bug (home-assistant/core#150292) — even though the same
            # attribute displays correctly in Developer Tools and is
            # reachable from Python. The active-warning attributes below
            # (title, priority, region, valid_from, valid_to, hint) are
            # already top-level scalars and were never affected; this
            # gives the upcoming case the same, reliably-templatable
            # shape.
            #
            # The nested `next_warning` dict is kept too — for scripts,
            # pyscript, and any consumer reading attributes directly in
            # Python, where the bug does not apply, dropping it would be
            # exactly the kind of information loss this project has
            # avoided everywhere else.
            attrs["next_warning_title"] = soonest.title
            attrs["next_warning_level"] = soonest.level
            attrs["next_warning_priority"] = soonest.priority
            attrs["next_warning_region"] = soonest.region
            attrs["next_warning_hint"] = soonest.hint
            attrs["next_warning_valid_from"] = (
                soonest.valid_from.isoformat() if soonest.valid_from else None
            )
            attrs["next_warning_valid_to"] = (
                soonest.valid_to.isoformat() if soonest.valid_to else None
            )
            attrs["next_warning"] = {
                "title": soonest.title,
                "level": soonest.level,
                "priority": soonest.priority,
                "region": soonest.region,
                "hint": soonest.hint,
                "valid_from": soonest.valid_from.isoformat() if soonest.valid_from else None,
                "valid_to": soonest.valid_to.isoformat() if soonest.valid_to else None,
            }

        if warning is None or not warning.is_active:
            return attrs

        attrs.update({
            "alarm_id": warning.alarm_id,
            "priority": warning.priority,
            "title": warning.title,
            "hint": warning.hint,
            "region": warning.region,
            "signature": warning.signature,
            "valid_from": warning.valid_from.isoformat() if warning.valid_from else None,
            "valid_to": warning.valid_to.isoformat() if warning.valid_to else None,
        })

        # v0.2.6 audit (SWF-026-002): concurrent warnings are surfaced in
        # full. The state carries the most severe; this carries all of
        # them, because a frost warning alongside a thunderstorm warning
        # is two distinct things to act on.
        all_warnings = getattr(coordinator, "warnings", None) or []
        if len(all_warnings) > 1:
            attrs["concurrent_warnings"] = [
                {
                    "title": w.title,
                    "level": w.level,
                    "priority": w.priority,
                    "valid_to": w.valid_to.isoformat() if w.valid_to else None,
                }
                for w in all_warnings
            ]
        attrs["warning_count"] = len(all_warnings)
        return attrs
