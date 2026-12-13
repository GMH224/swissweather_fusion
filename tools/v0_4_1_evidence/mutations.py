"""Deliberate code breaks for v0.4.1. Each must make at least one test fail."""
import subprocess, sys, pathlib
ROOT = pathlib.Path(__file__).resolve().parents[2]  # the release folder
P = ROOT / "custom_components/swissweather_fusion"
W, C, R, H, L, CO = (P/"clients/radar_hdf5_worker.py", P/"clients/combiprecip.py", P/"redaction.py",
                     P/"health.py", P/"clients/http_limits.py", P/"coordinator.py")
M = [
 ("W1 external storage accepted", W, "        if raster.external:\n", "        if False and raster.external:\n"),
 ("W2 virtual dataset accepted", W, "        if raster.is_virtual:\n", "        if False:\n"),
 ("W3 any link type accepted", W, "    if not isinstance(link, h5py.HardLink):", "    if False:"),
 ("W4 raster size unlimited", W, "        if rows * cols > MAX_RASTER_CELLS:", "        if False:"),
 ("W5 block size unlimited", W, "            if chunk_bytes > MAX_CHUNK_BYTES:", "            if False:"),
 ("W6 any filter accepted", W, "            if filter_id not in ALLOWED_FILTERS:", "            if False:"),
 ("W7 no memory limit", W, "    resource.setrlimit(resource.RLIMIT_AS, (MAX_ADDRESS_SPACE, MAX_ADDRESS_SPACE))\n", ""),
 ("W8 no CPU limit", W, "    resource.setrlimit(resource.RLIMIT_CPU, (MAX_CPU_SECONDS, MAX_CPU_SECONDS))\n", ""),
 ("W9 non-2D accepted", W, "        if raster.ndim != 2:", "        if False:"),
 ("C1 no wall timeout", C, "            timeout=RADAR_WORKER_TIMEOUT_SECONDS,\n", ""),
 ("C2 full HA environment to worker", C, "            env=env,\n", "            env=dict(os.environ, **env),\n"),
 ("C3 -I dropped", C, '[sys.executable, "-I", RADAR_WORKER_SCRIPT', '[sys.executable, RADAR_WORKER_SCRIPT'),
 ("C4 raster length unchecked", C, "    if rows < 0 or cols < 0 or len(raw) != rows * cols * 8:", "    if rows < 0 or cols < 0:"),
 ("C5 signal not reported", C, "    if proc.returncode < 0:\n        signum", "    if False:\n        signum"),
 ("C6 size precheck removed", C, "    if len(data) > MAX_RADAR_DOWNLOAD_BYTES:\n        raise ValueError(\"CombiPrecip file is above", "    if False:\n        raise ValueError(\"CombiPrecip file is above"),
 ("C7 sentinels dropped", C, "    if raw is None:\n        return None\n    try:\n        return float(raw)", "    if True:\n        return None\n    try:\n        return float(raw)"),
 ("C8 redirects followed", C, "            allow_redirects=False,\n", ""),
 ("C9 3xx accepted", C, "            if resp.status != 200:\n                raise ValueError(\n                    f\"CombiPrecip asset answered", "            if False:\n                raise ValueError(\n                    f\"CombiPrecip asset answered"),
 ("H1 health stores raw text", H, "        text = redact_error_text(str(err))", "        text = str(err)"),
 ("R1 name=value rule off", R, '    text = _SENSITIVE_PARAM_RE.sub(lambda m: m.group("pre") + "[SECRET_REDACTED]", text)\n', ""),
 ("R2 coordinate params off", R, '    text = _COORDINATE_PARAM_RE.sub(lambda m: m.group("pre") + "[COORDINATE_REDACTED]", text)\n', ""),
 ("R3 coordinate path off", R, '    text = _COORDINATE_PATH_RE.sub("/[COORDINATE_REDACTED]/[COORDINATE_REDACTED]", text)\n', ""),
 ("R4 bearer rule off", R, '    text = _BEARER_RE.sub(lambda m: m.group(1) + " [SECRET_REDACTED]", text)\n', ""),
 ("CO1 SRF UpdateFailed raw", CO, '{redact_error_text(str(err))}"\n            ) from None', '{err}"\n            ) from None'),
 ("L1 Content-Length ignored", L, "        if announced is not None and announced > limit:", "        if False:"),
 ("L2 off-by-one at limit", L, "        if total > limit:", "        if total >= limit:"),
 ("L3 streaming unlimited", L, "        if total > limit:", "        if False:"),
 ("L4 content type unchecked", L, "    if content_type is not None:\n        _check_content_type", "    if False:\n        _check_content_type"),
 ("L5 meteoblue unbounded", P/"clients/meteoblue.py", "payload = await read_json(resp)", "payload = await resp.json()"),
 ("L6 SRF text unbounded", P/"clients/srf.py", "body_text = await read_text(resp)", "body_text = await resp.text()"),
 ("L7 Wetter-Alarm default limit", P/"clients/wetteralarm.py", "response, content_type=None, limit=WETTERALARM_MAX_RESPONSE_BYTES", "response, content_type=None"),
 ("MF1 old h5py floor", P/"manifest.json", '"h5py>=3.16.0"', '"h5py>=3.10.0"'),
]
caught = 0
for name, path, a, b in M:
    src = path.read_text()
    n = src.count(a)
    if n < 1:
        print(f"{name:38s} PATTERN NOT FOUND"); continue
    path.write_text(src.replace(a, b, 1))
    try:
        r = subprocess.run([sys.executable, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider", "tests/"],
                           cwd=ROOT, capture_output=True, text=True, timeout=900)
        failed = r.returncode != 0
        first = next((l for l in r.stdout.splitlines() if l.startswith("FAILED")), "")
    finally:
        path.write_text(src)
    caught += failed
    print(f"{name:38s} {'CAUGHT' if failed else 'SURVIVED'}  {first[7:90]}", flush=True)
print(f"{caught}/{len(M)} caught")
