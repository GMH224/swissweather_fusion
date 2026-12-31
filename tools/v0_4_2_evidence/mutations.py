"""Deliberate code breaks for v0.4.2. Each must make at least one test fail.

    <python with homeassistant==2026.12.3> tools/v0_4_2_evidence/mutations.py
"""
import os
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]  # the release folder
P = ROOT / "custom_components/swissweather_fusion"
S, I, F, W, O, T, C, K, CO, V = (P / x for x in (
    "sensor.py", "__init__.py", "config_flow.py", "clients/wetteralarm.py", "clients/open_meteo.py",
    "clients/srf.py", "clients/combiprecip.py", "const.py", "coordinator.py", "provider_validation.py"))
M = [
    ("A1 back to 6 hours", K, "WETTERALARM_LOOKAHEAD = timedelta(days=365)", "WETTERALARM_LOOKAHEAD = timedelta(hours=6)"),
    ("A2 overflow on nonsense date", W, "return self.valid_from - moment <= within", "return moment >= self.valid_from - within"),
    ("A3 latest first", S, "            soonest = not_yet_active[0]", "            soonest = not_yet_active[-1]"),
    ("A4 severity tie-break lost", S, "-(w.priority or 0),", "(w.priority or 0),"),
    ("A5 list not capped", S, "not_yet_active[:_MAX_UPCOMING_WARNINGS]", "not_yet_active"),
    ("A6 count missing", S, '        attrs["upcoming_warning_count"] = len(not_yet_active)\n', ""),
    ("A7 upcoming counts as active", W, "lookahead if lookahead is not None else timedelta(0)", "lookahead if lookahead is not None else timedelta(days=365)"),
    ("E1 NaN elevation accepted", V, "    if not math.isfinite(number) or not ELEVATION_MIN_M <= number <= ELEVATION_MAX_M:", "    if number < ELEVATION_MIN_M or number > ELEVATION_MAX_M:"),
    ("E2 range unchecked", V, "    if not math.isfinite(number) or not ELEVATION_MIN_M <= number <= ELEVATION_MAX_M:", "    if not math.isfinite(number):"),
    ("E3 grid elevation unchecked", O, 'valid_elevation_m(payload.get("elevation"))', 'payload.get("elevation")'),
    ("E4 lookup unchecked", O, "return valid_elevation_m(elevations[0])", "return float(elevations[0])"),
    ("E5 stored elevation unchecked", I, "elevation_effective = valid_elevation_m(stored_elevation)", "elevation_effective = stored_elevation"),
    ("T1 any token type", T, "if not isinstance(token, str) or not token.strip():", "if not token:"),
    ("T2 values in the error", T, "(received: {fields})", "{payload!r}"),
    ("L1 versions not kept", C, "            self.reader_libraries = {", "            _unused = {"),
    ("L2 logged every poll", CO, "        self._libraries_logged = True\n", ""),
    ("L3 old HDF5 not a warning", CO, 'log = _LOGGER.warning if major in ("0", "1") else _LOGGER.info', "log = _LOGGER.info"),
    ("H1 update listener back", I, "    # v0.4.2 (SWF-042-005): no update listener here", "    async def _l(h, e):\n        await h.config_entries.async_reload(e.entry_id)\n    entry.async_on_unload(entry.add_update_listener(_l))\n    # v0.4.2 (SWF-042-005): no update listener here"),
    ("H2 options do not reload", F, "config_entries.OptionsFlowWithReload", "config_entries.OptionsFlow"),
    ("H3 stale key kept on reauth", F, "            new_options.pop(CONF_SRF_CONSUMER_KEY, None)\n", ""),
    ("H4 unique id not updated", F, "                    unique_id=self.unique_id,\n", ""),
    ("H5 un-renderable validator", F, "_LATITUDE_VALIDATOR = vol.All(_finite_float,", "_LATITUDE_VALIDATOR = vol.All(lambda v: float(v),"),
    ("H6 old validation library", F, "import probatio as vol", "import voluptuous as vol"),
    ("P1 storage period ignored", F, "user_input.get(\n                CONF_PURGE_DAYS, DEFAULT_PURGE_DAYS\n            )", "DEFAULT_PURGE_DAYS"),
    ("P2 0 treated as empty", F, "user_input.get(\n                CONF_PURGE_DAYS, DEFAULT_PURGE_DAYS\n            )", "user_input.get(CONF_PURGE_DAYS) or DEFAULT_PURGE_DAYS"),
    ("B1 old baseline", ROOT / "hacs.json", "2026.12.3", "2026.10.0"),
]
ENV = {**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
RUNS = (["tests/test_v0_4_2.py", "tests/test_v0_2_6_warnings.py",
         "tests/test_v0_1_24_lifecycle.py", "tests/test_v0_3_2_runtime_surfaces.py"],
        ["-p", "pytest_asyncio.plugin", "tests_ha"])
caught = 0
for name, path, a, b in M:
    source = path.read_text()
    if source.count(a) != 1:
        print(f"{name:32s} PATTERN FOUND {source.count(a)}x")
        continue
    path.write_text(source.replace(a, b))
    try:
        first = ""
        for args in RUNS:
            r = subprocess.run([sys.executable, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider", *args],
                               cwd=ROOT, env=ENV, capture_output=True, text=True, timeout=600)
            if r.returncode:
                first = next((line for line in r.stdout.splitlines() if line.startswith(("FAILED", "ERROR"))), "collection error")
                break
    finally:
        path.write_text(source)
    caught += bool(first)
    print(f"{name:32s} {'CAUGHT' if first else 'SURVIVED'}  {first[7:100]}", flush=True)
print(f"{caught}/{len(M)} caught")
