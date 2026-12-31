"""Constants for the SwissWeather Fusion integration.

See DEVELOPER.md in the repository root for the full architecture rationale
(why two models, why EMA instead of gradient boosting, why each source was
chosen or rejected). This module only holds the concrete values; the "why"
lives in the docs so it isn't lost in code comments nobody reads.
"""
from __future__ import annotations

from datetime import timedelta

DOMAIN = "swissweather_fusion"

# ---------------------------------------------------------------------------
# Config entry keys
# ---------------------------------------------------------------------------
CONF_LATITUDE = "latitude"
CONF_LONGITUDE = "longitude"
CONF_ELEVATION_LOOKED_UP = "elevation_looked_up"  # from Open-Meteo Elevation API
CONF_ELEVATION_OVERRIDE = "elevation_override"  # user-entered, e.g. from DGPS
CONF_ELEVATION_EFFECTIVE = "elevation_effective"  # override if set, else looked-up

CONF_STATION_TEMP_ENTITY = "station_temp_entity"
CONF_STATION_HUMIDITY_ENTITY = "station_humidity_entity"
CONF_STATION_PRESSURE_ENTITY = "station_pressure_entity"
# Rain / wind entities intentionally not present yet — added when the local
# station gains those sensors (see plan doc §2).

CONF_SRF_CONSUMER_KEY = "srf_consumer_key"
CONF_SRF_CONSUMER_SECRET = "srf_consumer_secret"
CONF_METEOBLUE_API_KEY = "meteoblue_api_key"
CONF_METEONOMIQS_API_KEY = "meteonomiqs_api_key"
# Optional — Open-Meteo's free tier needs no key at all. This is only for
# their paid/commercial tier, which raises rate limits and uses dedicated
# infrastructure — it does NOT make CH1/CH2/D2 refresh more often, since
# that's fixed by MeteoSwiss/DWD's own model run schedule regardless of
# tier. See clients/open_meteo.py for the customer- hostname requirement
# that comes with using a key.
CONF_OPEN_METEO_API_KEY = "open_meteo_api_key"

CONF_PURGE_DAYS = "purge_days"  # 0 = forever (explicit opt-in only)

# v0.1.24 (P1-22 / IND-12): whether the configured station pressure entity
# already reports MEAN SEA LEVEL pressure, or the raw pressure measured at
# the station's own altitude.
#
# This is not a nicety — it is unresolvable automatically. Netatmo, the
# reference station for this project, publishes BOTH values: "Pressure"
# (which Netatmo normalizes to mean sea level using the GPS altitude
# captured during setup) and "AbsolutePressure" (the raw measurement).
# Home Assistant's Netatmo integration exposes both, and both carry
# device_class: atmospheric_pressure — so the entity selector in
# config_flow.py physically cannot distinguish them. The user has to say.
#
# Default is False (station-level / absolute), because that is the
# physically honest reading and the one this project's reference
# installation actually uses. When False, StationCoordinator reduces the
# reading to sea level via unit_conversion.reduce_station_pressure_to_sea_level
# before storing, so that station pressure is comparable with every
# provider's forecast pressure (all of which are MSL — see
# clients/open_meteo.py's pressure_msl and clients/meteoblue.py's
# sealevelpressure).
CONF_STATION_PRESSURE_IS_SEA_LEVEL = "station_pressure_is_sea_level"
DEFAULT_STATION_PRESSURE_IS_SEA_LEVEL = False

# v0.1.24 fix (P1-29): the options flow's "blank means keep existing"
# backfill is correct and necessary for the four REQUIRED credentials,
# because a masked password field cannot be pre-filled. Applied uniformly
# it also made the one genuinely optional credential impossible to
# remove, so a user could never return to Open-Meteo's free tier. Same
# tri-state checkbox pattern already established for
# CONF_CLEAR_ELEVATION_OVERRIDE.
CONF_CLEAR_OPEN_METEO_API_KEY = "clear_open_meteo_api_key"
# v0.1.23 fix (L-10): how often RetentionCoordinator actually runs
# purge_older_than() — see coordinator.py. purge_days controls the
# retention *window*; this controls the *check frequency*, and the two are
# deliberately independent — retention is a slow-moving housekeeping
# concern, so once/day is plenty regardless of what window the user
# configures, and there's no reason it should share a schedule with any
# of the polling coordinators above.
RETENTION_CHECK_INTERVAL = timedelta(hours=24)
# v0.1.24 fix (IND-06): this was 0 — "keep forever" — and the setup flow
# never asked, so every installation silently defaulted to unbounded
# SQLite growth on the SD-card / HA-Green class hardware this integration
# targets. Each changed Open-Meteo run inserts on the order of 5
# variables x up to 168 forecast hours per model, across three models,
# plus SRF and meteoblue.
#
# 90 days is chosen deliberately: comfortably longer than both
# INITIAL_LOOKBACK_DAYS (14, the learning warm-up window) and the
# 168-hour forecast horizon, so nothing the models actually consume is
# ever purged out from under them, while still bounding the file. 0 is
# still accepted and still means forever — it is now an explicit opt-in
# rather than the silent default.
DEFAULT_PURGE_DAYS = 90

# Toggleable diagnostic event recorder (v0.1.9) — off by default, since it
# only accumulates data when someone has explicitly asked to watch
# closely, not as a standing background cost. See diagnostics_recorder.py
# and diagnostics.py.
CONF_DIAGNOSTIC_LOGGING_ENABLED = "diagnostic_logging_enabled"
DEFAULT_DIAGNOSTIC_LOGGING_ENABLED = False
DIAGNOSTIC_EVENT_BUFFER_SIZE = 1000

# ---------------------------------------------------------------------------
# Sources (Model A blend experts)
# ---------------------------------------------------------------------------
SOURCE_CH1 = "ch1"
SOURCE_CH2 = "ch2"
SOURCE_ICON_D2 = "icon_d2"
SOURCE_SRF = "srf"
SOURCE_METEOBLUE = "meteoblue"

ALL_FORECAST_SOURCES = (
    SOURCE_CH1,
    SOURCE_CH2,
    SOURCE_ICON_D2,
    SOURCE_SRF,
    SOURCE_METEOBLUE,
)

# v0.2.4 (SWF-024-001): the blend's own output, stored back as a
# pseudo-source so it can be reconciled like any other.
#
# Until v0.2.4 nothing measured whether fusion actually helps.
# bucket_stats recorded how wrong each individual PROVIDER was; the
# blended answer — the number the user actually sees — was never checked
# against anything. The project's central claim, that learned bias
# correction across five sources beats the best single source, was
# therefore untested and untestable.
#
# Deliberately NOT a member of ALL_FORECAST_SOURCES: including it would
# feed the blend its own output and make the fusion self-referential.
# It is reconciled, and never consumed.
SOURCE_BLEND = "blend"

# Lead offsets at which the blend records itself for verification.
# A handful of representative horizons rather than all 168 hours, which
# would multiply forecast_snapshots volume for no analytical gain — the
# question is how skill varies with lead time, and six points answer it.
BLEND_VERIFICATION_LEAD_HOURS = (1, 3, 6, 12, 24, 48)

# ---------------------------------------------------------------------------
# v0.3.0 (W0 / ARC-05): the paired blend-vs-best-source comparison
# ---------------------------------------------------------------------------
# **Why a second mechanism when BLEND_VERIFICATION_LEAD_HOURS above already
# exists.** v0.2.4 recorded the blend back into forecast_snapshots as a
# pseudo-source so it would be reconciled "like any other". That much
# works. What does not work is the COMPARISON built on top of it, and the
# reason is that the two sides of that comparison are not measured over
# the same thing:
#
#   * a provider writes a bucket_stats sample for every reconcilable hour
#     of every run — for CH1 at 3-hour cadence over a 33-hour horizon,
#     roughly two hundred samples per measurement per day, spread across
#     all three lead-time buckets;
#   * the blend writes at six lead offsets only, none of which exceeds
#     48 hours, so it never occupies the `long` bucket at all.
#
# Aggregating each side over its own sample population and comparing the
# two means is not a comparison of skill. It is a comparison of two
# different lead-time distributions, and since error grows with lead
# time, it is biased in the blend's favour before any skill is involved.
#
# Worse, the blend pseudo-source accumulates an ema_bias of its own, so
# its reported ema_abs_error is the error of a POST-HOC DEBIASED blend —
# and the published forecast receives no such correction. The number
# reported as the blend's accuracy therefore described a forecast that
# was never shown to anyone.
#
# The consequence is that `blend_beats_best_source` could read True while
# the shipped product was worse than simply using its best input. That is
# the exact failure pattern DEVELOPER.md §7.2 warns about: a passing
# condition satisfiable without the thing being true.
#
# So: same target hour, same lead offset, same measurement, for the blend
# and every source at once, recorded as ONE row. The blend is graded on
# the value it actually published; each source is graded on the debiased
# value that actually entered the blend, which is the honest
# counterfactual ("would this one source, bias-corrected, have been
# better?"). See storage/db.py: blend_comparison.
BLEND_COMPARISON_LEAD_HOURS = BLEND_VERIFICATION_LEAD_HOURS

# Below this many reconciled pairs at a given (measurement, lead offset),
# no verdict is reported for that cell — the sensor shows None with the
# sample count beside it, rather than a number that reads as a finding.
#
# 30 is not a significance test; it is a floor beneath which a difference
# of a few tenths of a degree is obviously noise. The report exposes
# sample_count for every cell precisely so that the reader, not this
# constant, decides what is enough.
BLEND_COMPARISON_MIN_SAMPLES = 30

# How many reconciled pairs to hold in the report window. At 24 target
# hours x 6 lead offsets x 3 measurements = 432 rows/day, this is roughly
# 120 days — comfortably longer than the 2-3 month evaluation the release
# is built to support, and bounded so the table cannot grow without limit
# on an installation whose purge_days is 0.
BLEND_COMPARISON_MAX_ROWS = 55_000

# ---------------------------------------------------------------------------
# v0.3.0 (W0 / ARC-04): model run initialisation time
# ---------------------------------------------------------------------------
# Until v0.3.0 `issued_at` was the time this integration FIRST SAW a run,
# and lead-time buckets were derived from it. That understates true lead
# time by the provider's publication lag, and the lag is not the same
# across sources. Measured live on 2026-09-10:
#
#   meteofrance_arome_france_hd   init 06:00Z, available 11:09Z  -> 5h09m
#   meteoswiss_icon_ch1           init 09:00Z, available 10:56Z  -> 1h56m
#
# Two sources sitting in the same lead-time bucket are therefore being
# graded at forecast horizons that differ by over three hours, and
# bucket_stats reads that difference as a skill difference. A 24-hour-wide
# bucket absorbs some of it; the paired comparison above, which keys on an
# exact lead offset, does not.
#
# The metadata API is free (Open-Meteo documents metadata calls as not
# counted against request limits), so this costs one cheap request per
# model per refresh.
#
# **Verified live on 2026-09-10**, against two different providers so the
# path could not be provider-scoped by coincidence:
#
#   .../data/meteoswiss_icon_ch1/static/meta.json  -> 200, expected shape
#   .../data/dwd_icon_d2/static/meta.json          -> 200, expected shape
#
# Both fixtures are committed under tests/fixtures/. Verifying against two
# providers rather than one is the whole point: a single confirmation
# would not distinguish "this path is the pattern" from "this path happens
# to work for MeteoSwiss".
#
# Should the path change upstream anyway, every fetch 404s,
# run_initialised_at stays None, lead_time_basis stays 'poll', and the
# integration behaves exactly as v0.2.8 did. That degradation is
# deliberate: see OpenMeteoClient.async_fetch_model_metadata.
#
# What the same measurement showed about the CURRENT blend, recorded here
# because it tempers the finding above: at the 15:00Z run, ICON-CH1's lag
# was 1h52m and ICON-D2's 1h29m — a spread of 22 minutes, not hours. Among
# the three Open-Meteo sources this integration blends today, poll-time
# attribution therefore misfiles very little; a 24-hour-wide bucket
# absorbs 22 minutes comfortably. The 3h13m spread that makes ARC-04
# blocking is specifically an AROME-vs-ICON problem, and AROME is not in
# this release. Run time is recorded now because the paired comparison
# keys on exact lead offsets, where 22 minutes is no longer negligible,
# and because W4 cannot start without this data already flowing.
OPEN_METEO_METADATA_URL_TEMPLATE = "https://{host}/data/{model}/static/meta.json"

# Only the Open-Meteo-served sources have a metadata endpoint. SRF and
# meteoblue expose no run initialisation time, so they keep the 'poll'
# basis and that fact is recorded per row rather than averaged silently
# into buckets alongside run-relative rows.
OPEN_METEO_METADATA_MODELS = {
    SOURCE_CH1: "meteoswiss_icon_ch1",
    SOURCE_CH2: "meteoswiss_icon_ch2",
    SOURCE_ICON_D2: "dwd_icon_d2",
}

# Runs update every 3 hours; refreshing metadata hourly is comfortably
# often enough to catch a new run and cheap enough not to matter.
MODEL_METADATA_REFRESH_INTERVAL = timedelta(hours=1)

# Recorded per forecast_snapshots row so a bucket's provenance is
# knowable. Mixing run-relative and poll-relative lead times in one bucket
# without recording which is which would be a new instance of exactly the
# defect class this release exists to measure.
LEAD_TIME_BASIS_POLL = "poll"
LEAD_TIME_BASIS_RUN = "run"

# CombiPrecip is deliberately NOT in ALL_FORECAST_SOURCES: it's ground-truth
# radar observation, not a forecast to bias-correct, and never enters Model
# A's bucket_stats. It's a Model B feature only. See plan doc §10.
SOURCE_COMBIPRECIP = "combiprecip"

# Meteonomiqs is, like CombiPrecip, a Model B input rather than a Model A
# blend expert — it's used for its nowcast/CAPE signal, not routinely
# bias-corrected like the forecast sources in ALL_FORECAST_SOURCES.
SOURCE_METEONOMIQS = "meteonomiqs"

# ---------------------------------------------------------------------------
# Poll intervals
# ---------------------------------------------------------------------------
# CH1 / CH2 / ICON-D2 don't use a fixed interval — the coordinator checks
# each model's own last_run_availability_time via Open-Meteo's metadata API
# before fetching, rather than guessing a buffer. See plan doc §2.
OPEN_METEO_CHECK_INTERVAL = timedelta(minutes=15)

SRF_POLL_INTERVAL = timedelta(minutes=45)

# meteoblue: seasonal schedule, both 3 calls/day (credit-neutral). Hours are
# in local time; the coordinator converts to UTC internally.
METEOBLUE_SUMMER_MONTHS = (3, 4, 5, 6, 7, 8, 9, 10)  # Mar-Oct
METEOBLUE_SUMMER_HOURS_LOCAL = (12, 16, 20)
METEOBLUE_WINTER_HOURS_LOCAL = (6, 12, 18)
METEOBLUE_MAX_BONUS_CALLS_PER_EVENT = 1

# v0.1.24 fix (P1-06): meteoblue had per-day and per-event caps but NOTHING
# bounding the annual total, so the local control plane could authorize
# more than the provider budget allows:
#
#   3 scheduled/day x 8,000 credits x 365 = 8.76M  (inside the 10M cap)
#   4 calls/day     x 8,000 credits x 365 = 11.68M (exceeds it)
#
# Both figures come from clients/meteoblue.py's own module docstring —
# 8,000 credits per call flat, against a 10M/year account cap, confirmed
# against a live test call during original planning. Not a guessed
# placeholder.
#
# Note the allocation this implies: 3 scheduled calls/day is 1,095
# calls/year, leaving 155 bonus calls/year. That is a deliberate
# trade-off (scheduled coverage is worth more than bonus responsiveness),
# not an accident of the arithmetic.
METEOBLUE_ANNUAL_CALL_BUDGET = 10_000_000 // 8_000  # = 1250 calls/year

# v0.1.24 fix (P1-09): _last_scheduled_call_hour was only ever updated on
# SUCCESS, so a failing scheduled call re-entered the call path on every
# 5-minute poll for the rest of that hour — up to ~12 attempts, each
# spending a real API credit against the annual ceiling above. 3x the
# poll interval bounds retry frequency within a still-unserviced slot
# without giving up on retries entirely.
METEOBLUE_SCHEDULED_RETRY_COOLDOWN = timedelta(minutes=15)
# v0.1.17 fix: Meteonomiqs's bonus-call path had no per-day cap at all —
# only the overall 1000-calls/year budget check — confirmed in production
# to allow it firing every 5 minutes if the cross-model trigger kept
# re-evaluating true, burning the annual budget in days. Same daily
# philosophy as meteoblue's cap above: one bonus call per storm scenario,
# per day, regardless of how many times the trigger condition re-fires.
METEONOMIQS_MAX_BONUS_CALLS_PER_EVENT = 1

# v0.1.24 (P1-19 — audit finding REFUTED, deliberately unchanged): the
# external audit claimed MeteoSwiss publishes CombiPrecip on a ~10-minute
# cycle and that polling at 5 minutes wasted requests. MeteoSwiss's own
# open-data documentation lists the update frequency for the CombiPrecip
# 60-minute-total product (CPC) as 5 MINUTES, the same as PRECIP (RZC)
# and PRECIP-SV (TZC). The "60 minute" in the product name is the
# ACCUMULATION WINDOW, not the publication interval — the two appear to
# have been conflated in the audit.
#
# This value is therefore correct as it stands and must not be "fixed" to
# 10 minutes; doing so would halve the radar update rate for no benefit
# v0.3.1 (SWF-ICS-010/057/066): physical bounds for a CombiPrecip
# one-hour accumulation, applied to the DECODED value.
#
# The forecast path has had a bounds barrier since v0.1.24 (P1-23); the
# radar path never did, so a corrupted calibration attribute or a garbled
# raster could put NaN or an absurd accumulation into radar_observations
# and from there into the storm score.
#
# 400 mm/h is far above any credible Swiss hourly total — the national
# record is an order of magnitude below it — and is chosen to reject
# decode failures rather than to second-guess meteorology. Anything at or
# near this value is a broken file, not a cloudburst.
# v0.3.1 (SWF-ICS-011): how far into the future a radar product's own
# timestamp may sit before the reading is refused. Small, because the only
# legitimate cause is clock skew between the producer and this host; a
# genuinely future-dated measurement does not exist.
# v0.3.1 (SWF-ICS-008/026/070): hard ceiling on the CombiPrecip binary
# download. A CPC product is a few hundred kilobytes; 64 MB is two orders
# of magnitude of headroom and still small enough that refusing at this
# point protects a Raspberry Pi from an unbounded allocation.
MAX_RADAR_DOWNLOAD_BYTES = 64 * 1024 * 1024

# v0.3.1 (SWF-ICS-058): per-event cap on diagnostic detail text.
MAX_DIAGNOSTIC_DETAIL_CHARS = 2000

RADAR_CLOCK_SKEW_TOLERANCE = timedelta(minutes=5)

RADAR_ACCUM_MIN_MM = 0.0
RADAR_ACCUM_MAX_MM = 400.0

# and would also corrupt RADAR_FRESHNESS_LIMIT below, which is derived
# from it. tests/test_combiprecip.py pins this with a citation so the
# same change cannot be reintroduced silently.
COMBIPRECIP_POLL_INTERVAL = timedelta(minutes=5)

# v0.1.24 fix (P1-13): Home Assistant's DataUpdateCoordinator keeps
# serving its last successful .data indefinitely across repeated failed
# refreshes, so a stalled CombiPrecip feed could influence the storm
# score forever. 2x the (correct, 5-minute) product cadence, which
# tolerates exactly one missed publication before a reading is considered
# stale.
RADAR_FRESHNESS_LIMIT = timedelta(minutes=10)

# v0.1.24 fix (P1-16): MeteoSwiss encodes a radar quality code directly in
# the CombiPrecip FILENAME — CPCyyjjjHHMMQ_00060.*.h5, where Q is a single
# digit 0-9 and 9 is best. That is strictly more reliable than the
# optional ODIM_H5 quality1/data1 sub-group, which is genuinely optional
# even within the format spec and may never be populated in practice.
# Points whose quality code is CONFIRMED below this threshold are
# excluded from scoring; points whose quality is UNKNOWN (None) are NOT
# excluded, since treating unknown as bad would risk silently disabling
# the radar signal entirely.
RADAR_QUALITY_MINIMUM_CODE = 5

# Upwind sampling points for CombiPrecip (same downloaded grid, extract 4
# pixels instead of 1 — negligible extra cost since the whole grid is
# already in memory after one HDF5 parse).
#
# v0.1.24 fix (P1-15): these distances were previously commented as
# corresponding to "~20/35/60 minute lead times at typical storm-cell
# propagation speed". That is a specific, checkable timing claim which
# was never validated against this project's own data, and it is made
# worse by P1-14: what CombiPrecip reports is a ONE-HOUR ACCUMULATION,
# so a spatial sample of it cannot carry a 20-minute arrival time in the
# first place. The minute figures have been dropped entirely. The points
# remain distance-graded evidence — closer means more imminent, which is
# defensible — but no timing claim is attached to them.
#
# Bearing is FROM the configured location TOWARD where weather is coming
# from (225° = southwest) — a fixed default, not dynamically recomputed
# from actual wind direction. See DEVELOPER.md for why v0 uses a fixed
# bearing and what upgrading to dynamic wind-direction sampling would
# require.
UPWIND_BEARING_DEGREES = 225.0  # SW
UPWIND_DISTANCES_KM = (30.0, 45.0, 70.0)
UPWIND_POINT_LABELS = ("near", "mid", "far")  # nearest -> farthest upwind

# Meteonomiqs (wetter.com PWA v4.0) — 1000 calls/year total. Two distinct
# obligations, not one: (1) MeteoSwiss/Meteonomiqs's own confirmation that
# the API key is revoked after ~30 days of inactivity, so at least one call
# per day is made unconditionally as a keep-alive, using the nowcast
# endpoint (dual-purpose: keeps the key alive AND is itself a genuinely
# useful Model B data point, not wasted traffic); (2) event-triggered bonus
# calls when Model B's own signals suggest something developing, same
# pattern as meteoblue's allowance. Both draw from the same annual pool.
# 365 keep-alive calls/year leaves ~635/year (~1.7/day average) of
# headroom for bonus calls — comfortable even in an active storm season.
# See DEVELOPER.md ("Why Meteonomiqs needs a daily heartbeat").
METEONOMIQS_ANNUAL_CALL_BUDGET = 1000
METEONOMIQS_KEEPALIVE_MAX_DAYS_BETWEEN_CALLS = 30  # their stated revocation window
METEONOMIQS_KEEPALIVE_INTERVAL = timedelta(days=1)  # polled far more often than
                                                      # the 30-day limit requires,
                                                      # for safety margin
# v0.1.23 cleanup: METEONOMIQS_MAX_CALLS_PER_EVENT (a duplicate of
# METEONOMIQS_MAX_BONUS_CALLS_PER_EVENT above, which is the constant
# actually used) was removed here — dead code with no references anywhere
# in production or tests.

# v0.1.23 fix (own-review finding — "Meteonomiqs hourly forecast fetched
# but never used"): the seasonal /forecast/hourly call's pressure/precip
# data was parsed into MeteonomiqsCoordinator.last_hourly_forecast and then
# never read again by anything — not persisted, not exposed on a sensor,
# not fed into Model B, despite const.py's own comment further below
# describing this call as "a straight upgrade" of the mandatory keep-alive
# specifically because it's "useful for Model B" during these months. That
# usefulness was never actually wired up. Rather than invent new Model B
# scoring behavior that wasn't specified anywhere, the fix persists this
# data into forecast_snapshots (so it's durable and available for future
# use / manual correlation) under variable names distinctly prefixed with
# the source name — the same pattern SRF's own daily-only fields already
# use (see clients/srf.py's _DAY_FIELD_MAP comment) specifically so this
# can NEVER be picked up by Model A's blend even by accident: Meteonomiqs
# is deliberately excluded from ALL_FORECAST_SOURCES above and stays that
# way. See MeteonomiqsCoordinator._async_fetch_hourly_forecast.
METEONOMIQS_HOURLY_VARIABLE_PREFIX = "meteonomiqs_"

# During the same Mar-Oct storm-season window already established for
# meteoblue's schedule (kept identical deliberately, rather than
# introducing a third date range to track), the mandatory daily keep-alive
# call uses /forecast/hourly (pressure, precipitation — plain, non-premium
# tier; CAPE was hoped for via /forecast2 but that endpoint turned out to
# be paid and unavailable, see DEVELOPER.md) instead of /nowcast, at local
# noon. This is NOT an extra call — either one satisfies the same
# keep-alive requirement, so the daily budget cost is identical; it's a
# straight upgrade of what that one mandatory call returns during the
# months it's actually useful for Model B. Outside this window, the
# keep-alive reverts to the plain nowcast call. See DEVELOPER.md ("Why
# Meteonomiqs needs a daily heartbeat").
METEONOMIQS_FORECAST_SEASON_MONTHS = METEOBLUE_SUMMER_MONTHS
METEONOMIQS_FORECAST_CALL_HOUR_LOCAL = 12

STATION_POLL_INTERVAL = timedelta(minutes=5)

MODEL_B_SCORING_INTERVAL = timedelta(minutes=5)

# ---------------------------------------------------------------------------
# Model A: bucket dimensions
# ---------------------------------------------------------------------------
SEASON_DJF = "DJF"
SEASON_MAM = "MAM"
SEASON_JJA = "JJA"
SEASON_SON = "SON"
# v0.4.0: the season is no longer part of the learning bucket key. Every
# bucket is stored under this one value. Why: the learning memory is now a
# 3-day half-life (LEARNING_HALF_LIFE_DAYS), which follows the seasons by
# itself; a season key only added an empty-bucket restart on the first
# day of every season (1 Dec, 1 Mar, 1 Jun, 1 Sep). See DEVELOPER.md
# "v0.4.0 learning".
SEASON_ALL = "ALL"

# v0.4.0 (C2): learning memory as a half-life in DAYS, independent of how
# many forecast runs a source delivers. Each stored forecast row is one
# learning sample; a source that delivers 20 runs a day used to forget
# 20 times faster than one with 2, giving live memories of 5-15 hours.
# Each row now carries weight 1/k of one day's sample, where k is the
# number of rows of that source and lead bucket for the same target hour
# (models/model_a.alpha_for_samples). Replayed on a real installation
# (15 Sep - 15 Nov 2026): 3 days beats today's rules for temperature at
# every lead and is neutral or better for humidity and pressure; 10 days
# (the backtest's recommendation) was worse for humidity and pressure,
# whose station offsets drift over days.
LEARNING_HALF_LIFE_DAYS = 3.0

LEAD_TIME_SHORT = "short"      # < 24h
LEAD_TIME_MEDIUM = "medium"    # 24-72h
LEAD_TIME_LONG = "long"        # > 72h

LEAD_TIME_SHORT_MAX_HOURS = 24
LEAD_TIME_MEDIUM_MAX_HOURS = 72

# EMA responsiveness (alpha), by lead_time_bucket. Short buckets adapt fast
# (regime changes matter), long buckets smooth heavily (sparser, noisier
# data per bucket). See plan doc §3.
EMA_ALPHA_BY_LEAD_TIME = {
    LEAD_TIME_SHORT: 0.15,
    LEAD_TIME_MEDIUM: 0.08,
    LEAD_TIME_LONG: 0.04,
}

# Below this many samples, a bucket's correction is not trusted — serve the
# raw forecast instead. Starting point only; revisit once real fill rates
# are observed (plan doc §3).
MIN_SAMPLES_TO_TRUST_BUCKET = 5

# v0.4.0 (C3): error persistence. When the blend was wrong an hour ago, it
# tends to be wrong the same way for the next few hours. The published
# temperature/humidity/pressure for 1..PERSISTENCE_MAX_LEAD_HOURS hours
# ahead is shifted by phi(L) times the latest observed error of the
# 1-hour forecast. phi is fitted per lead by least squares (through the
# origin) over the last PERSISTENCE_WINDOW_DAYS of the paired comparison,
# clipped to [0, PERSISTENCE_PHI_MAX] (damped, never anti-persistent),
# and only once PERSISTENCE_MIN_PAIRS pairs exist. Leads between the
# fitted ones are interpolated; beyond 6 h the replay found no gain and,
# for humidity at 12 h, a loss.
PERSISTENCE_MAX_LEAD_HOURS = 6
PERSISTENCE_FIT_LEADS = (1, 3, 6)
PERSISTENCE_WINDOW_DAYS = 30
PERSISTENCE_MIN_PAIRS = 7 * 24
PERSISTENCE_PHI_MAX = 0.9

EMA_WEIGHT_EPSILON = 0.01  # avoids divide-by-zero when ema_abs_error is 0

# Approximate environmental lapse rate, used only for the optional
# lapse-rate pre-correction when a precise elevation is configured.
LAPSE_RATE_C_PER_1000M = 6.5

# ---------------------------------------------------------------------------
# Model B: storm-onset classifier
# ---------------------------------------------------------------------------
TENDENCY_WINDOWS_MINUTES = (10, 30, 60)

# v0 threshold rule defaults — a starting point, not tuned against real data
# yet. See DEVELOPER.md for the reasoning and plan doc §4.
V0_PRESSURE_DROP_HPA_THRESHOLD = 1.0  # over the 30-min window
V0_HUMIDITY_RISE_PCT_THRESHOLD = 8.0  # over the 30-min window
V0_TRIGGER_PROBABILITY = 0.65  # synthetic "probability" v0 reports when the rule fires

# Graduated probability by which upwind CombiPrecip point shows significant
# precipitation, used for the "storm in ~30 minutes" indicator (blinds
# automation, etc). "far" (~60min out) contributes a modest probability,
# "near" (~20min out) or precip already at the local point contributes a
# high one — this is a hand-crafted v0 heuristic, not yet a trained model.
# See DEVELOPER.md for the v0 -> v1 (XGBoost/LightGBM) upgrade path once
# enough storm_predictions/storm_events data exists to train on.
# v0.1.24 fix (P1-14): this constant was named ..._MMH_THRESHOLD and
# applied to a field named precip_rate_mmh, as though CombiPrecip
# reported an instantaneous rain rate. MeteoSwiss's own open-data
# documentation is explicit that it does not:
#
#   CPC  "Combiprecip 60-minute total"  unit mm    accumulation over 1 hour
#   RZC  "PRECIP"                       unit mm/h  instantaneous rain rate
#
# This project fetches CPC (see STAC_COLLECTION and the CPC/_00060 asset
# contract in clients/combiprecip.py), so the value is millimetres
# accumulated over the preceding hour. Renamed and re-derived rather than
# merely re-documented, because the threshold's NUMERIC meaning was
# wrong, not just its label.
#
# 0.5 mm accumulated in the preceding hour is retained as the detection
# floor: it is roughly the smallest accumulation that reliably indicates
# real precipitation rather than radar noise, and it stays comparable
# with the previous behaviour for the steady-rain case where an hourly
# accumulation and an hourly-average rate coincide numerically. It is
# still a v0 heuristic, not a calibrated figure — see the caveat in
# DEVELOPER.md.
RADAR_PRECIP_ACCUM_MM_THRESHOLD = 0.5  # mm accumulated over the preceding hour
UPWIND_POINT_PROBABILITY = {
    "far": 0.30,
    "mid": 0.55,
    "near": 0.75,
}
LOCAL_POINT_PROBABILITY = 0.90  # precip already detected at the configured location

STORM_PREDICTION_UPPER_CROSSING_THRESHOLD = 0.5

# v0.1.24 fix (P1-12): every interval Meteonomiqs' nowcast returned was
# folded into max(risk_values) regardless of how far in the future it
# was, so a high-risk interval hours out could raise a score presented as
# "storm within the near term". The filter is an OVERLAP test against
# [now, now + this), not a "starts after now" test — the latter would
# wrongly exclude the currently-active interval, which by definition
# began slightly before now.
METEONOMIQS_NOWCAST_TARGET_WINDOW = timedelta(minutes=30)

# ---------------------------------------------------------------------------
# Storm-event reconciliation (v0.1.24, P2-08)
# ---------------------------------------------------------------------------
# Nothing in v0.1.23 ever called SwissWeatherDB.insert_storm_event(), so
# storm_events — the ground-truth table the entire Model B v1 plan depends
# on — could never fill from runtime operation.
#
# StormEventReconciliationCoordinator closes that loop: for any
# storm_predictions row whose follow-up window has fully elapsed, it
# fetches the real station and radar observations across that window and
# checks them against Model B's OWN existing v0 thresholds
# (V0_PRESSURE_DROP_HPA_THRESHOLD, RADAR_PRECIP_ACCUM_MM_THRESHOLD),
# reusing the live scorer's definition of a storm signature rather than
# inventing a second, divergent one.
STORM_RECONCILIATION_INTERVAL = timedelta(minutes=30)
# How long after a prediction its outcome is considered settled. Matches
# the "storm in ~30 minutes" claim the score is used for, with generous
# margin for a slow-moving cell.
STORM_FOLLOW_UP_WINDOW = timedelta(minutes=90)
# Only predictions that were actually worth checking are reconciled — a
# score that never crossed the reporting threshold has no outcome to
# confirm.
STORM_RECONCILIATION_MIN_PROBABILITY = STORM_PREDICTION_UPPER_CROSSING_THRESHOLD

# ---------------------------------------------------------------------------
# Weather condition mapping (v0.1.24, P2-10)
# ---------------------------------------------------------------------------
# Four separate call sites collapsed every non-rain condition to "sunny".
# This threshold adds a "cloudy" branch. It is an explicitly
# plausible-but-unvalidated proxy: high relative humidity with no
# significant precipitation often but not always means overcast. It is
# NOT calibrated cloud-cover data — none of the five providers this
# project consumes is queried for cloud cover today. Disclosed as a v0
# heuristic in DEVELOPER.md rather than presented as a measurement.
CONDITION_CLOUDY_HUMIDITY_THRESHOLD = 90.0

# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------
DB_FILENAME = "swissweather_fusion.db"


# ---------------------------------------------------------------------------
# Station pressure plausibility (v0.2.1, SWF-P1-009)
# ---------------------------------------------------------------------------
# Bounds on the value AFTER any sea-level reduction. Deliberately wide —
# the world record range for mean sea level pressure is roughly 870 hPa
# (typhoon Tip) to 1084 hPa (Siberia), and Swiss extremes sit comfortably
# inside 960-1050. Anything outside this is not weather; it is a
# configuration error, most likely the sea-level setting being inverted.
#
# Narrower than provider_validation's 800-1100 storage bounds on purpose:
# that range must accommodate raw STATION pressure at altitude (a sensor
# at 2000 m legitimately reads ~795 hPa), whereas by this point the value
# is supposed to already be sea-level normalised.
PRESSURE_PLAUSIBLE_MIN_HPA = 870.0
PRESSURE_PLAUSIBLE_MAX_HPA = 1085.0


# ---------------------------------------------------------------------------
# Station pressure cross-check against the providers (v0.2.3, SWF-023-001)
# ---------------------------------------------------------------------------
# How far the station's processed pressure may sit from the provider
# consensus before it is treated as a configuration error rather than
# weather.
#
# Why an absolute-bounds check was not enough: PRESSURE_PLAUSIBLE_MAX_HPA
# is 1085, just above the 1084 hPa world record, which is correct for
# "is this physically possible" and useless for "is this correctly
# configured". A sea-level-normalised reading that gets reduced a second
# time gains roughly 65 hPa at 540 m — so on a 1024 hPa day it lands at
# 1090 and is caught, while on a 1010 hPa day it lands at 1075 and is
# not. The error is identical; only the weather differs.
#
# The providers are the right reference because all of them report MSL
# pressure and models agree closely on it — typically within about 2 hPa
# for the same hour. 25 hPa is therefore far outside any legitimate
# disagreement (roughly a 200 m altitude error) while still an order of
# magnitude below the ~65 hPa signature of a double reduction.
STATION_PRESSURE_REFERENCE_TOLERANCE_HPA = 25.0


# ---------------------------------------------------------------------------
# Station cross-check tolerances (v0.2.4, SWF-024-002)
# ---------------------------------------------------------------------------
# How far a station reading may sit from the provider consensus before it
# is discarded as a configuration error rather than accepted as weather.
#
# These are deliberately GENEROUS. They exist to catch gross errors — an
# undeclared Fahrenheit sensor, a stuck humidity element, a doubly
# reduced pressure — not calibration drift or genuine microclimate. A
# thermometer above a patio legitimately reads several degrees above a
# 1 km model grid cell on a sunny afternoon, and that difference is real
# signal the learning SHOULD absorb as provider bias.
#
# Rejecting narrowly would therefore destroy the very thing Model A is
# built to learn. So: reject only the implausible, but EXPOSE the delta
# always, via the diagnostic sensors, so slow drift is visible even
# though it is not rejected.
#
# Temperature: 20 K. An undeclared Fahrenheit sensor reading 68 against a
# forecast of 20 gives 48 K, comfortably caught; a sunny-wall siting
# error of 5-8 K is not, and should not be.
# Humidity: 40 pp. A stuck element at 0 or 100 %RH against a typical 60 %
# gives 40-60 pp; ordinary sensor disagreement is a few points.
STATION_REFERENCE_TOLERANCES = {
    "temperature": 20.0,
    "humidity": 40.0,
    "pressure": STATION_PRESSURE_REFERENCE_TOLERANCE_HPA,
}


# ---------------------------------------------------------------------------
# Forecast freshness weighting (v0.2.4, SWF-024-003)
# ---------------------------------------------------------------------------
# Verified provider model cadences. ICON-CH1 runs 8x/day and ICON-CH2
# 4x/day (MeteoSwiss; confirmed independently by Open-Meteo's model
# table). ICON-D2 runs 8x/day. SRF recomputes roughly hourly. meteoblue
# computes its own models twice daily, but OUR staleness there is set by
# the 3-calls-per-day credit budget, not by the model — so its effective
# cadence is ours, not theirs.
SOURCE_UPDATE_CADENCE = {
    SOURCE_CH1: timedelta(hours=3),
    SOURCE_CH2: timedelta(hours=6),
    SOURCE_ICON_D2: timedelta(hours=3),
    SOURCE_SRF: timedelta(hours=1),
    SOURCE_METEOBLUE: timedelta(hours=8),
}

# The freshness curve is CENTRED on each source's mean run age
# (cadence/2), not on zero. This matters more than the shape.
#
# ema_abs_error is learned from samples whose ages are spread across the
# source's cadence, so the AVERAGE staleness penalty is already baked
# into the learned weight — ICON-CH2 already scores slightly worse partly
# because its data is typically older. A curve that only ever reduced the
# weight would therefore penalise the same staleness twice: once
# historically, once live.
#
# Centring means E[f] is approximately 1 over a cycle, so the learned
# weight keeps its meaning and only DEVIATIONS from normal staleness are
# corrected. It also halves the oscillation amplitude, since the swing is
# symmetric about current behaviour rather than always downward.
#
# The amplitude is capped conservatively. Neither the true skill-decay
# curve nor its magnitude is known, and bucket_stats will eventually
# measure it — under-correcting is the right error to make until then.
FRESHNESS_MAX_BOOST = 1.2
FRESHNESS_MIN_FACTOR = 0.8

# Beyond this multiple of its own cadence a source is not merely stale,
# it is failing — a stuck feed rather than normal ageing. The historical
# average does not cover that case, so the decay becomes asymmetric and
# continues below the symmetric floor toward the cold-start weight.
FRESHNESS_OVERDUE_MULTIPLE = 2.0
FRESHNESS_OVERDUE_FLOOR = 0.3


# ---------------------------------------------------------------------------
# Convective instability thresholds (v0.2.5, SWF-025-001)
# ---------------------------------------------------------------------------
# Until v0.2.5 Model B had no instability input at all. Its own module
# docstring and const.py both recorded that CAPE "was hoped for but
# turned out to require a paid tier" — a conclusion drawn from
# Meteonomiqs' /forecast2 and then carried for several releases without
# being re-checked against the other providers. Open-Meteo supplies CAPE
# and convective inhibition free for all three ICON models.
#
# What this changes: Model B was a rain-APPROACH detector — station
# pressure/humidity tendency plus upwind radar — with nothing describing
# whether the atmosphere could actually convect. It could not distinguish
# steady frontal rain arriving from the southwest from a developing
# thunderstorm overhead.
#
# The CAPE bands below are the conventional operational ranges. They are
# textbook figures, not tuned against this location, and are therefore a
# v0 heuristic exactly like the radar thresholds — see DEVELOPER.md.
# storm_events now accumulates, so they become measurable rather than
# permanent assumptions.
CAPE_MARGINAL_JKG = 300.0     # weak instability; showers possible
CAPE_MODERATE_JKG = 1000.0    # thunderstorms plausible given a trigger
CAPE_STRONG_JKG = 2500.0      # severe potential

# Convective inhibition is reported as a negative number; more negative
# is a stronger cap. Below this the atmosphere is effectively lidded and
# high CAPE alone should NOT raise the score — capped instability is the
# classic false-alarm case, and getting it wrong in the other direction
# would make the score cry wolf on every warm afternoon.
CIN_STRONG_CAP_JKG = -75.0

# Contribution of instability alone. Deliberately below
# V0_TRIGGER_PROBABILITY: CAPE describes POTENTIAL, not an event in
# progress. It should raise concern and support a radar or tendency
# signal, never fire the trigger by itself on a merely unstable
# afternoon.
CAPE_MARGINAL_PROBABILITY = 0.20
CAPE_MODERATE_PROBABILITY = 0.45
CAPE_STRONG_PROBABILITY = 0.60


# ---------------------------------------------------------------------------
# Official severe-weather warnings (v0.2.6, SWF-026-001)
# ---------------------------------------------------------------------------
SOURCE_WETTERALARM = "wetteralarm"

# 20 minutes, not the 60 SECONDS the upstream project used.
#
# A severe-weather warning is the rarest event class this integration
# handles — most days produce none at all — and the upstream cadence
# meant 1,440 requests/day against an unauthenticated third-party
# endpoint, more aggressive than this project's radar polling for
# genuinely fast-changing data. Warnings are issued hours ahead by a
# human-supervised process; 20 minutes is far inside any useful
# response window and is a fifteenth of the request volume.
WETTERALARM_POLL_INTERVAL = timedelta(minutes=20)

# A location further than this from the nearest catalogued town is
# almost certainly outside Switzerland, where Wetter-Alarm has no
# coverage. Warning silently on a 200 km-distant match would be worse
# than reporting no coverage: it would look like "no warnings" rather
# than "wrong country".
WETTERALARM_MAX_POI_DISTANCE_KM = 25.0


# How far ahead a published-but-not-yet-started warning is surfaced.
#
# v0.2.7 (SWF-027-001) set this to 6 hours, reasoning from the summer
# "Gewittergefahr" advisory, which is issued a few hours ahead.
#
# v0.4.2 (SWF-042-001): effectively no limit. On 30 Dec 2026 a winter
# alarm for the next morning (start 09:00) was on Wetter-Alarm's website
# while this integration showed nothing at all, because the start was
# more than 6 hours away. Storm, snow and frost alarms are published a day
# or more ahead, and that notice is their whole point. The publisher
# decides when a warning is worth announcing; hiding an announced one is
# not this integration's call. A year only guards against a nonsense
# date in the feed.
WETTERALARM_LOOKAHEAD = timedelta(days=365)


# ---------------------------------------------------------------------------
# v0.3.3 (backlog items 19 + 20): which runtime coordinator owns each
# source's SourceHealth — the ONE place this is written down.
#
# Before v0.3.3 the mapping lived in two hand-written copies: sensor.py's
# _get_health() and diagnostics.py's source_health loop. v0.2.6 added
# Wetter-Alarm to the list of sources that GET telemetry sensors, but to
# neither copy — so its four health sensors could only ever show
# "unknown" / 0, and the diagnostics export omitted it entirely, while
# the coordinator itself was polling successfully. Both now read this
# mapping, and tests/test_v0_3_3_solar.py fails if any telemetry source
# is missing from it.
#
# Open-Meteo's three models share one coordinator whose `health` is a
# dict keyed by source; every other owner holds a single SourceHealth.
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# v0.3.4: reference station — measured 10-minute data from the nearest
# MeteoSwiss SwissMetNet station that measures global radiation (Taenikon
# for the reference installation), exposed for downstream consumers. Observation only:
# it never enters the Class A learning, whose reference stays the user's
# own station.
# ---------------------------------------------------------------------------
SOURCE_REFERENCE_STATION = "reference_station"
CONF_REFERENCE_STATION = "reference_station"   # SMN abbreviation; empty = nearest
REFERENCE_STATION_POLL_INTERVAL = timedelta(minutes=10)
# MeteoSwiss publishes within ~10-20 minutes. Older than this, the values
# are no longer "current" and the key sensors report unknown rather than
# an hour-old reading presented as now.
REFERENCE_STATION_MAX_AGE = timedelta(minutes=60)
# Nearest stations probed (in distance order) for global radiation, and
# the distance beyond which "nearest" stops being a meaningful reference.
REFERENCE_STATION_CANDIDATES = 5
REFERENCE_STATION_MAX_DISTANCE_KM = 50.0
# Station metadata and parameter descriptions change rarely.
REFERENCE_STATION_META_REFRESH = timedelta(hours=24)
# v0.3.5: the `recent_values` attribute of the reference station sensor —
# every 10-minute record of this window, oldest first (36 records). A
# consumer that rebuilds hours from it may need 5 of 6 records per hour;
# a single polled "latest" record misses some because MeteoSwiss
# publishes with a varying delay.
REFERENCE_STATION_RECENT_WINDOW = timedelta(hours=6)

SOURCE_HEALTH_OWNER: dict[str, str] = {
    SOURCE_CH1: "open_meteo_coordinator",
    SOURCE_CH2: "open_meteo_coordinator",
    SOURCE_ICON_D2: "open_meteo_coordinator",
    SOURCE_SRF: "srf_coordinator",
    SOURCE_METEOBLUE: "meteoblue_coordinator",
    SOURCE_COMBIPRECIP: "combiprecip_coordinator",
    SOURCE_METEONOMIQS: "meteonomiqs_coordinator",
    SOURCE_WETTERALARM: "wetteralarm_coordinator",
    SOURCE_REFERENCE_STATION: "reference_station_coordinator",
}
