# SwissWeather Fusion v0.4.1 — Release Audit (ICS)

**Release type:** security maintenance. No change to forecasts, learning,
storage schema, entities or configuration.
**Origin:** the v0.4.0 security review of 13 Dec 2026, which fuzzed every
external input, ran a static scan and audited the dependencies (§2).
**Verification:** 1065 tests passing (1010 carried, 55 new, 4 adapted, 1 race
fixed), package pyflakes clean, 32 targeted mutations all caught (§6). The
review's reproducer files and fuzz campaigns were rerun against the built
code (§5). Schema version 7. Minimum Home Assistant 2026.10.0 (unchanged).
New minimum dependency: h5py 3.16.0.

---

## 1. Scope

| ID | Finding (v0.4.0) | Severity | Fix |
|---|---|---|---|
| SWF-SEC-001 | Radar HDF5 parsed by libhdf5 inside Home Assistant: a corrupt file crashes the process (segfault), freezes it (endless loop in C, 100 % CPU), exhausts memory (2.1 MB file → 2.2 GB) or reads other files on the host | High impact, low likelihood | Parse in an isolated, resource-limited child process; structural checks before any read; h5py ≥ 3.16 |
| SWF-SEC-002 | API key (meteoblue, commercial Open-Meteo) and home coordinates written in clear text into the "last auth/data error" sensor states and the recorder history | Medium, no attacker needed | Shape-based redaction in `SourceHealth.record_error` and in every `UpdateFailed` message built from an exception |
| SWF-SEC-003 | Eleven JSON/text reads without a size limit (380 MB body → 2.25 GB memory) | Low–medium | One bounded reader, 8 MB per response |
| SWF-SEC-004 | Radar download followed redirects past the host allowlist | Low | Redirects disabled; anything but HTTP 200 is a failed poll |

Out of scope, verified unchanged: forecasts, learning, blend, comparison,
database, entities, attributes, units and timing.

## 2. The review (v0.4.0, 13 Dec 2026)

- **Parser fuzzing:** 24 parser entry points (Open-Meteo, meteoblue,
  Meteonomiqs, SRF, Wetter-Alarm, MeteoSwiss SMN, CombiPrecip STAC, forecast
  validation), 3,000 structure-aware mutations each (72,000 cases), seeded
  with the real arguments captured from the test suite. Result: every
  failure was an ordinary Python exception, caught by the coordinators as one
  failed poll. Parsers do pass NaN and ±inf through (Python's JSON accepts
  them), but `provider_validation` stops them before storage, the station path
  rejects non-finite readings, and learning-bucket updates are finite-checked.
  No path to poison the learning was found.
- **Radar HDF5:** about 20,000 byte-mutated files through the production
  path, plus purpose-built hostile files. One 2-byte change → SIGSEGV
  (reproducible); two others → endless loop inside libhdf5 that no Python
  timeout can interrupt; a 2.1 MB compressed file → 2.2 GB peak memory; external
  raw storage, external links and virtual datasets made h5py read other files
  on the host (proved by reading byte 23 of a test file as "23.0 mm").
- **Pure-Python alternative (pyfive 1.3.1):** survived the three libhdf5
  reproducers, but on the same 20,000 mutations crashed the process once
  (SIGBUS from its memory-mapped reads), used more than 1 GB on 57 files, and
  4.1 GB on the bomb. Not adopted: it trades one set of defects for another
  and has never read a real MeteoSwiss file. MeteoSwiss publishes CombiPrecip
  only as ODIM HDF5, so the format cannot be avoided; containment is the fix.
- **Static scan (bandit):** 11 "SQL injection" hits, all fixed table/column
  names or `?` placeholders (false positives). No eval/exec/pickle/yaml/
  subprocess (before this release), no disabled TLS. Every request has a
  timeout. The radar host allowlist resisted every bypass tried (userinfo,
  suffix, port, scheme, backslash, encoded slash, trailing dot).
- **Dependencies (pip-audit):** no known vulnerability in h5py, numpy, pyproj
  or aiohttp. pip-audit does not see the libhdf5 C library bundled in h5py,
  which has many 2025 CVEs for malformed files (heap overflows up to 1.14.6).
- **Secrets:** the log and the diagnostics export were already redacted
  (v0.1.20, v0.1.24); the health sensors were not (SEC-002, reproduced with a
  fake key against a local server).

## 3. Design

### SEC-001 — isolated radar reader

`clients/radar_hdf5_worker.py` runs as `python -I radar_hdf5_worker.py
<site-dir>` with the file bytes on stdin. It imports nothing from the
integration. Before reading any data it requires hard links for every group
it uses, and refuses external storage, external or soft links, virtual
datasets, non-2-D or non-numeric rasters, rasters above 4 M cells, compressed
blocks above 16 MB and filters other than HDF5's built-in ones. It reads only
the 12 metadata fields the integration uses and the raster, and returns a
JSON header plus the raster as float64. Limits inside the worker: 768 MB
address space, 15 s CPU, no file writes, no core dumps. The parent
(`combiprecip._run_radar_worker`) starts it with a fixed argv (no shell), a
minimal environment (no Home Assistant variables, HDF5 plugins disabled,
one BLAS thread) and a 25 s wall-clock timeout, and trusts nothing on stdout
unless the exit code is 0 and the raster length matches the header. Every
failure becomes a ValueError → `UpdateFailed` → one failed radar poll.

The sampling logic (`_extract_from_parts`) is the v0.3.1 code unchanged,
operating on the worker's numbers instead of the open h5py file. The
temporary file is gone: bytes go to the worker over a pipe.

Cost: one short-lived Python process per radar poll (every 5 minutes):
about 0.15–0.25 s on the build machine (similar to an Intel N100/N150 host),
estimated 0.5–1 s on a Raspberry Pi.

### SEC-002 — redaction of error text

`redaction.redact_error_text` removes, by shape: `name=value` and
`"name": "value"` for credential-like names (apikey, key, token,
access_token, client_secret, password, consumer_key/secret, …), Bearer/Basic
values, `lat/lon/latitude/longitude=` values, coordinates as consecutive path
segments (Meteonomiqs) and lat,lon pairs (SRF). Shape rather than value,
because `SourceHealth` has no access to the configuration. Applied in
`SourceHealth.record_error` (all 10 call sites) and to the SRF, CombiPrecip,
Wetter-Alarm and reference-station `UpdateFailed` messages and the
Meteonomiqs keep-alive log line. Ordinary messages pass unchanged.

### SEC-003 / SEC-004 — bounded responses, no radar redirects

`clients/http_limits.py`: `read_json` / `read_text` replace aiohttp's
`resp.json()` / `resp.text()` in Open-Meteo (4), meteoblue, Meteonomiqs (2),
Wetter-Alarm, SRF (2) and the CombiPrecip catalogue. A declared
Content-Length above 8 MB is refused before reading; a body without one is cut
off when it passes 8 MB. Exception: the Swiss-wide Wetter-Alarm list gets 32 MB,
because each alarm lists every location it covers (6,261 in the bundled
index), and refusing the list on a country-wide storm day would lose the
warnings exactly when they matter; a test reads a synthetic 9 MB list. The
Content-Type rule of `resp.json()` is kept (aiohttp's own ContentTypeError),
including the two calls that disabled it. Real forecast responses are tens to
a few hundred kB (the largest is Open-Meteo's, about 40 hourly variables). The
radar file request sets `allow_redirects=False` and fails on anything but
HTTP 200.

## 4. Real radar file

The worker's checks must accept what MeteoSwiss actually serves. The build
environment cannot reach data.geo.admin.ch, but the collector recorded the
complete layout of a real file on 26 Sep 2026 (`layout_check.txt` in the radar
archive): ODIM_H5/V2_4, raster float64 640 × 710 at `/dataset1/data1/data`,
nodata NaN, undetect +inf, gain 1, offset 0, byte-string date/time, int32
sizes, all groups hard-linked. Not recorded: the raster's chunking and
compression.

- A replica with every recorded group, attribute type and value, in four
  storage layouts (contiguous; one gzip block as R's rhdf5 writes by
  default; 64 × 71 blocks with shuffle; 10 × 10 blocks), is accepted in each
  case and returned cell-for-cell identical to a direct h5py read
  (NaN and inf included). The largest possible single block of this raster
  is 3.6 MB, under the 16 MB block limit.
- On the same four files, 1,600 random points over Switzerland give
  **identical values, times and quality codes from v0.4.0 and v0.4.1**
  (943 wet, the rest dry or no data).
- The test `test_real_combiprecip_layout_is_accepted_unchanged` keeps this
  layout in the suite (three storage variants).
- `tools/v0_4_1_evidence/check_real_radar.py` downloads the newest real
  file and runs the worker on it exactly as the integration does. To be run
  once on the collector VM (Ubuntu) before installing (§8); the post-install check
  covers the same question from the live installation.

## 5. Rerun of the review against the built code

| Input | v0.4.0 | v0.4.1 |
|---|---|---|
| Reproducer: 2-byte change (SIGSEGV) | Python process killed | ValueError "crashed the isolated reader (SIGSEGV)", 0.15 s |
| Reproducer: endless loop | never returns, 100 % CPU | ValueError "past its CPU time limit", 15 s |
| 2.1 MB decompression bomb | 2.2 GB peak memory | refused by raster size, 0.2 s, parent 66 MB |
| External raw storage → host file | host file read | refused before any read |
| External link, soft link loop, virtual dataset | followed / error | refused before any read |
| meteoblue 401 with fake key | key + coordinates in sensor state | `apikey=[SECRET_REDACTED]`, coordinates redacted |
| 40 MB JSON body to the meteoblue client | parsed in full | stopped at 8 MB (test, real aiohttp server) |
| Parser fuzz, 72,000 cases | no crash, no hang | identical profile (parsers unchanged) |
| Radar byte-mutation fuzz, 6,004 cases incl. the reproducers' seeds | process killed / frozen | 2 segfaults and 3 endless loops contained, every case a ValueError, slowest 21 s, parent never affected |

Scripts: `tools/v0_4_1_evidence/` (README there).

## 6. Tests and mutations

55 new tests (`tests/test_v0_4_1_security.py`), including the two real
reproducer files (`tests/fixtures/radar_security/`). A new test double,
`tests/http_fakes.py`, has no `json()`/`text()`/`read()`, so any client that
returns to an unbounded read fails its tests. Adapted: the SRF and Open-Meteo
response fakes (now body-based), the v0.4.0 version assertion, and the
radar end-to-end test (method renamed). Fixed: a pre-existing race in
`test_retention_defers_purge_and_starts_maintenance` (failed 4 in 25 runs under
CPU load because the maintenance could finish before the test's second cycle;
product behaviour correct; test start delay now 1 s; 25/25 under load).

| Area | Mutations | Caught |
|---|---|---|
| Worker checks: external storage, virtual, link type, raster size, block size, filters, 2-D | 7 | 7 |
| Worker limits: memory, CPU | 2 | 2 |
| Parent: wall timeout, environment, `-I`, raster length, signal report, size pre-check, sentinels | 7 | 7 |
| Radar redirects, non-200 answer | 2 | 2 |
| Redaction: health record, name=value, coordinate params, coordinate path, bearer, UpdateFailed | 6 | 6 |
| Bounded reads: Content-Length, off-by-one, streaming, content type, meteoblue, SRF, Wetter-Alarm limit | 7 | 7 |
| Manifest h5py floor | 1 | 1 |
| **Total** | **32** | **32** |

Script: `tools/v0_4_1_evidence/mutations.py`.

## 7. Risk and residuals

- **The worker runs as the Home Assistant user**, with network access (HA OS
  offers no practical way to remove it from an integration). A file crafted
  to *exploit* a libhdf5 heap overflow, rather than merely crash it, could
  still act inside that process for up to 15 s of CPU. This needs a
  malicious file served by data.geo.admin.ch over TLS. Crash, freeze, memory
  and file-escape cases are contained.
- **Shape-based redaction** catches credential names it knows. A provider
  that echoed a key under an unknown name in an error message would pass;
  none does today. The diagnostics export keeps its value-based redaction.
- **h5py 3.16** is installed by Home Assistant on the first start after the
  update (wheels exist for musl aarch64 and x86_64, Python 3.13 and 3.14);
  that start needs internet access once.
- **Parser NaN/inf** still leaves the parsers; it is stopped at storage by
  provider validation (unchanged, verified by the fuzz).

## 8. Post-install check

0. Before installing (optional, recommended): on the collector VM, run
   `python3 -I tools/v0_4_1_evidence/check_real_radar.py <release folder>`;
   it must print PASS.
1. Integration loads; no new warnings from SwissWeather Fusion in the log.
2. After 10 minutes: "combiprecip: last data error" is empty (or unchanged),
   and the radar sensors update every 5 minutes as before.
3. If you use a meteoblue or commercial Open-Meteo key: look at the history
   of "meteoblue/open_meteo: last auth error" and "last data error" from
   before the update. If `apikey=` appears, rotate the key with the provider.

## 9. Upgrade

HACS update (or replace `custom_components/swissweather_fusion`), restart. No
configuration change, no learning reset. Home Assistant installs h5py ≥ 3.16
during that restart.
