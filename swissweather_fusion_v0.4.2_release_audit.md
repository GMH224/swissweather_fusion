# SwissWeather Fusion v0.4.2 — Release Audit (ICS)

**Release type:** defect fix, small hardening, new Home Assistant baseline.
No change to forecasts, learning or storage. No configuration change.
**Trigger:** on 30 Dec 2026 a Wetter-Alarm warning starting at 09:00 the next
morning was on the publisher's website and not visible in the integration.
**Verification:** 1110 logic tests (1065 carried, of which 6 files adapted;
45 new) and 13 new tests inside a real Home Assistant 2026.12.3 core, all on
Python 3.14.6; 26 deliberate code breaks, all caught; parser fuzz rerun
(72,000 cases).
**Baseline:** Home Assistant 2026.12.3 (was 2026.10.0), which brings Python
3.14.2 or newer. Schema version 7 (unchanged).

## 1. Changes

| ID | Finding | Fix |
|---|---|---|
| SWF-042-001 | Announced alarms were hidden until 6 hours before their start (limit from v0.2.7, chosen for summer thunderstorms) | Every announced alarm for the location is shown as "next warning", however far ahead. New attributes `upcoming_warnings` (soonest first, at most 10) and `upcoming_warning_count`. The sensor state and "warning active" still change only when an alarm starts |
| SWF-042-002 | A NaN or infinite elevation from Open-Meteo was accepted, saved, and removed Open-Meteo's temperatures from the blend | Must be finite and −500…9000 m: at lookup, in each forecast response, and when a saved configuration loads (with a log warning) |
| SWF-042-003 | SRF token accepted without being text; the error message contained the whole response | Non-empty text only; the error names the fields received, never values |
| SWF-042-004 | Nothing showed which HDF5 C library reads the radar file | Reported by the isolated reader, in the diagnostics (`radar_reader`) and once in the log: a warning for HDF5 before 2.0 |
| SWF-042-005 | Home Assistant API use that is being phased out (§2) | Replaced |
| SWF-042-006 | Never tested inside a real Home Assistant | `tests_ha/`: the real core, fake providers, real radar reader process |
| SWF-042-007 | The storage period entered during first installation was ignored; the default of 90 days was saved instead | The entered value is saved, including 0 ("keep forever"). Existing installations are unaffected: a value set under Configure always applied |

SWF-042-002 and -003 come from an external review of v0.4.1 (17 Dec 2026).
The radar client's description also no longer says its file layout is
unconfirmed: a live installation has decoded real files since September 2026.

## 2. Home Assistant API review (against the 2026.12.3 source)

| Used until v0.4.1 | Status | Now |
|---|---|---|
| Own update listener plus reloads from the settings flows | Being phased out by Home Assistant; also reloaded the integration **twice** after Reconfigure and after re-entering the SRF key | `OptionsFlowWithReload` and `async_update_reload_and_abort`: exactly one reload |
| `voluptuous` | Replaced in Home Assistant by `probatio`; the old name works through an alias | `probatio` directly |
| `hass.data["integrations"]` | Private structure | `async_get_integration` |
| `FlowResult` | Generic type | `ConfigFlowResult` |

How "nothing announced for removal is used" was checked:
1. the deprecation markers in the 2026.12.3 source for every module this
   integration imports, and the developer blog up to 18 Dec 2026;
2. mypy against the real package with deprecation errors enabled: none;
3. the 13 real-core tests; 9 of them fail on any deprecation or
   blocking-call message Home Assistant logs;
4. a test that bans the known names, so they cannot come back.

Not changed: the coordinators do not pass their config entry explicitly.
Home Assistant requires that of its own integrations only, and its source
states it does not plan to enforce it for custom ones.

## 3. Tests inside a real Home Assistant

First installation through all forms (each rendered as the browser gets it),
setup, forecasts by service, diagnostics without secrets, unload and reload,
Reconfigure, re-entered SRF key (also after a failed setup), options, all
providers failing, the radar file through the real reader process, and the
reported alarm case. The same tests against v0.4.1 code: 9 of 13 fail,
including the alarm case, the double reloads and the ignored storage period.

The community test harness did not support 2026.12 at the time, so the tests
start the core through its own bootstrap.

## 4. Risk and residuals

- **Home Assistant older than 2026.12.3** cannot install this version (HACS
  enforces it).
- **New installation:** the current condition reads "unknown" until the next
  full hour, because the hour already running has no stored forecast. Not new
  and not changed; existing installations have history.
- The live Wetter-Alarm feed was not reachable from the build environment. The
  reported case is reproduced with a synthetic alarm in the recorded format.
- v0.4.1 residuals (audit v0.4.1 §7) are unchanged.

## 5. Post-install check

1. Integration loads, no new warnings from it in the log.
2. "Official weather warning": `has_next_warning` is `true` while an alarm for
   the location is announced on wetteralarm.ch.
3. Diagnostics download: `radar_reader` shows HDF5 2.0 or newer.

## 6. Upgrade

Home Assistant 2026.12.3 or newer first, then the HACS update (or replace
`custom_components/swissweather_fusion`) and restart. No learning reset.
