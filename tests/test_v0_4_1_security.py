"""v0.4.1 security release: regression tests for SWF-SEC-001 .. 004.

Found by the v0.4.0 security review of 13 December 2026 (input fuzzing of
every external source, a static scan and a dependency audit):

  SEC-001  radar HDF5 parsed by libhdf5 inside Home Assistant: a corrupt
           file could crash the process (segfault), freeze it (endless
           loop in C), exhaust memory (2 MB file -> 2.2 GB) or read other
           files on the host.
  SEC-002  API key and home coordinates written in clear text into the
           "last auth/data error" sensor states (and the recorder).
  SEC-003  JSON/text responses read without a size limit (380 MB body ->
           2.25 GB memory).
  SEC-004  radar download followed redirects past the host allowlist.

The two corrupt files in tests/fixtures/radar_security are the actual
reproducers from that review: a 2-byte change to a valid synthetic file in
each case. On v0.4.0 the first kills the Python process with SIGSEGV and
the second loops forever at 100 % CPU.
"""
import asyncio
import json
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import h5py
import numpy as np
import pytest

from swissweather_fusion import health, redaction
from swissweather_fusion.clients import combiprecip as cp
from swissweather_fusion.clients import http_limits
from swissweather_fusion.clients import radar_hdf5_worker as worker
from tests.http_fakes import FakeHTTPResponse

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "custom_components" / "swissweather_fusion"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "radar_security"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _point_on_pixel(row, col, *, xsize, ysize, ll=(7.0, 46.5), ur=(8.0, 47.5)):
    """A sampling point whose LV95 position falls on (row, col)."""
    ll_e, ll_n = cp.wgs84_to_lv95(latitude=ll[1], longitude=ll[0])
    ur_e, ur_n = cp.wgs84_to_lv95(latitude=ur[1], longitude=ur[0])
    easting = ll_e + (col + 0.5) / xsize * (ur_e - ll_e)
    northing = ur_n - (row + 0.5) / ysize * (ur_n - ll_n)
    return cp.SamplingPoint(label=f"r{row}c{col}", latitude=0.0, longitude=0.0,
                            easting=easting, northing=northing)


def _odim(path, *, xsize=10, ysize=10, data=None, gain=1.0, offset=0.0,
          nodata=-999.0, undetect=-1.0, date="20260725", time="120000", **ds_kwargs):
    with h5py.File(path, "w") as f:
        w = f.create_group("where")
        w.attrs.update(dict(xsize=xsize, ysize=ysize, LL_lon=7.0, LL_lat=46.5,
                            UR_lon=8.0, UR_lat=47.5))
        r = f.create_group("what")
        r.attrs["date"] = date
        r.attrs["time"] = time
        d1 = f.create_group("dataset1").create_group("data1")
        wh = d1.create_group("what")
        wh.attrs.update(dict(gain=gain, offset=offset, nodata=nodata, undetect=undetect))
        if data is None:
            data = np.zeros((ysize, xsize), "f4")
        d1.create_dataset("data", data=data, **ds_kwargs)
    return path


def _bytes(path):
    return Path(path).read_bytes()


def _one_point():
    return [_point_on_pixel(2, 3, xsize=10, ysize=10)]


# ---------------------------------------------------------------------------
# SEC-001: isolated radar reader
# ---------------------------------------------------------------------------
def test_reproducer_that_segfaulted_v040_is_now_one_failed_poll():
    """On v0.4.0 this file killed the Python process. It must now raise a
    ValueError in the parent, which the coordinator turns into UpdateFailed."""
    with pytest.raises(ValueError, match="crashed the isolated reader"):
        cp.extract_values_from_bytes(_bytes(FIXTURES / "crash_segfault.h5"), points=_one_point())


def test_reproducer_that_looped_forever_on_v040_is_stopped():
    """On v0.4.0 this file never returned. The worker's CPU limit ends it."""
    with pytest.raises(ValueError, match="CPU time limit"):
        cp.extract_values_from_bytes(_bytes(FIXTURES / "endless_loop.h5"), points=_one_point())


def test_valid_file_from_the_same_seed_still_reads():
    """The seed of both reproducers reads normally: the isolation refuses
    the damage, not the format."""
    seed = FIXTURES / "valid_small.h5"
    with h5py.File(seed, "r") as f:
        expected = float(f["dataset1/data1/data"][5, 7])
        ysize, xsize = f["dataset1/data1/data"].shape
    point = _point_on_pixel(5, 7, xsize=xsize, ysize=ysize)
    result = cp.extract_values_from_bytes(_bytes(seed), points=[point])
    assert result[0].precip_accum_mm_1h == pytest.approx(expected)


def test_worker_output_equals_direct_read_for_every_pixel_type(tmp_path):
    """Equivalence with the v0.4.0 in-process read: same value for every
    sampled pixel, including gain/offset, nodata and undetect cells, for
    integer and float rasters."""
    rng = np.random.default_rng(7)
    for dtype, gain, offset in (("u1", 0.05, 0.1), ("f4", 1.0, 0.0), ("u2", 0.01, 0.0)):
        raw = rng.integers(1, 200, size=(12, 15)).astype(dtype)
        raw[0, 0] = 255 if dtype != "f4" else -999.0  # nodata
        raw[1, 1] = 0                                  # undetect
        nodata = 255.0 if dtype != "f4" else -999.0
        path = _odim(tmp_path / f"{dtype}.h5", xsize=15, ysize=12, data=raw, gain=gain,
                     offset=offset, nodata=nodata, undetect=0.0,
                     compression="gzip", shuffle=True, chunks=(4, 5))
        points = [_point_on_pixel(r, c, xsize=15, ysize=12) for r in range(12) for c in range(15)]
        got = cp.extract_values_from_bytes(_bytes(path), points=points, quality=3)
        for p, value in zip(points, got):
            r, c = int(p.label[1:p.label.index("c")]), int(p.label[p.label.index("c") + 1:])
            v = float(raw[r, c])
            if v == nodata:
                assert value.precip_accum_mm_1h is None
            elif v == 0.0:
                assert value.precip_accum_mm_1h == 0.0
            else:
                assert value.precip_accum_mm_1h == pytest.approx(v * gain + offset)
            assert value.quality == 3
            assert value.valid_at.isoformat() == "2026-07-25T12:00:00+00:00"


def test_external_raw_storage_is_refused_before_any_read(tmp_path):
    secret = tmp_path / "pretend_secret.txt"
    secret.write_bytes(bytes(range(100)))
    path = tmp_path / "external.h5"
    with h5py.File(path, "w") as f:
        _odim_groups_only(f)
        f["dataset1/data1"].create_dataset("data", shape=(10, 10), dtype="u1",
                                           external=[(str(secret), 0, 100)])
    with pytest.raises(ValueError, match="stored outside the file"):
        cp.extract_values_from_bytes(_bytes(path), points=_one_point())


def _odim_groups_only(f, with_dataset1=True):
    w = f.create_group("where")
    w.attrs.update(dict(xsize=10, ysize=10, LL_lon=7.0, LL_lat=46.5, UR_lon=8.0, UR_lat=47.5))
    r = f.create_group("what")
    r.attrs["date"] = "20260725"
    r.attrs["time"] = "120000"
    if with_dataset1:
        d1 = f.create_group("dataset1").create_group("data1")
        d1.create_group("what").attrs.update(dict(gain=1.0, offset=0.0))


@pytest.mark.parametrize("kind", ["external_link", "soft_link"])
def test_links_out_of_the_file_are_refused(tmp_path, kind):
    other = _odim(tmp_path / "other.h5", data=np.full((10, 10), 7.0, "f4"))
    path = tmp_path / f"{kind}.h5"
    with h5py.File(path, "w") as f:
        _odim_groups_only(f, with_dataset1=False)
        f["dataset1"] = (h5py.ExternalLink(str(other), "/dataset1") if kind == "external_link"
                         else h5py.SoftLink("/dataset1"))
    with pytest.raises(ValueError, match="not stored in this file"):
        cp.extract_values_from_bytes(_bytes(path), points=_one_point())


def test_virtual_dataset_is_refused(tmp_path):
    src = tmp_path / "src.h5"
    with h5py.File(src, "w") as g:
        g.create_dataset("x", data=np.full((10, 10), 9.0, "f4"))
    path = tmp_path / "vds.h5"
    with h5py.File(path, "w") as f:
        _odim_groups_only(f)
        layout = h5py.VirtualLayout(shape=(10, 10), dtype="f4")
        layout[:] = h5py.VirtualSource(str(src), "x", shape=(10, 10))
        f["dataset1/data1"].create_virtual_dataset("data", layout)
    with pytest.raises(ValueError, match="virtual dataset"):
        cp.extract_values_from_bytes(_bytes(path), points=_one_point())


def test_decompression_bomb_by_raster_size_is_refused(tmp_path):
    """The review's bomb was 46341 x 46341 cells in a 2 MB file. Refused by
    shape before a single block is decompressed."""
    path = tmp_path / "big.h5"
    n = 3000  # 9 M cells, above the 4 M limit; zeros compress to almost nothing
    with h5py.File(path, "w") as f:
        _odim_groups_only(f)
        f["where"].attrs.update(dict(xsize=n, ysize=n))
        f["dataset1/data1"].create_dataset("data", shape=(n, n), dtype="u1",
                                           chunks=(500, 500), compression="gzip", fillvalue=0)
    assert path.stat().st_size < 1_000_000
    with pytest.raises(ValueError, match="above the limit"):
        cp.extract_values_from_bytes(_bytes(path), points=_one_point())


def test_decompression_bomb_by_block_size_is_refused(tmp_path):
    """Raster within the cell limit, but one block that would decompress
    to 32 MB: refused before reading."""
    n = 2048
    path = tmp_path / "block.h5"
    with h5py.File(path, "w") as f:
        _odim_groups_only(f)
        f["where"].attrs.update(dict(xsize=n, ysize=n))
        ds = f["dataset1/data1"].create_dataset("data", shape=(n, n), dtype="f8",
                                                chunks=(n, n), compression="gzip")
        ds[0, 0] = 1.0
    with pytest.raises(ValueError, match="compressed block"):
        cp.extract_values_from_bytes(_bytes(path), points=_one_point())


def test_non_builtin_filter_is_refused(tmp_path):
    """LZF ships with h5py but is not one of HDF5's built-in filters."""
    path = _odim(tmp_path / "lzf.h5", compression="lzf")
    with pytest.raises(ValueError, match="unsupported filter 32000"):
        cp.extract_values_from_bytes(_bytes(path), points=_one_point())


@pytest.mark.parametrize("data", [np.zeros((10,), "f4"), np.array([["a"] * 10] * 10, dtype="S1")])
def test_wrong_raster_shape_or_type_is_refused(tmp_path, data):
    path = tmp_path / "odd.h5"
    with h5py.File(path, "w") as f:
        _odim_groups_only(f)
        f["dataset1/data1"].create_dataset("data", data=data)
    with pytest.raises(ValueError, match="refused"):
        cp.extract_values_from_bytes(_bytes(path), points=_one_point())


def test_non_finite_sentinels_and_calibration_keep_their_v031_meaning(tmp_path):
    """The worker sends non-finite numbers as text; the parent restores
    them. A NaN nodata matches nothing; a NaN gain falls back to 1.0."""
    data = np.full((10, 10), 4.0, "f4")
    path = _odim(tmp_path / "nan.h5", data=data, gain=float("nan"), nodata=float("nan"),
                 undetect=float("inf"))
    got = cp.extract_values_from_bytes(_bytes(path), points=_one_point())
    assert got[0].precip_accum_mm_1h == 4.0


def test_garbage_and_empty_input_fail_cleanly():
    for data in (b"", b"not an hdf5 file at all", os.urandom(4096)):
        with pytest.raises(ValueError, match="unreadable"):
            cp.extract_values_from_bytes(data, points=_one_point())


def test_input_above_download_limit_is_refused_without_starting_the_worker(monkeypatch):
    monkeypatch.setattr(cp, "MAX_RADAR_DOWNLOAD_BYTES", 10)
    called = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: called.append(1))
    with pytest.raises(ValueError, match="size limit"):
        cp.extract_values_from_bytes(b"x" * 11, points=_one_point())
    assert called == []


def _stub_worker(tmp_path, body):
    script = tmp_path / "stub_worker.py"
    script.write_text(textwrap.dedent(body))
    return str(script)


def test_wall_clock_timeout_stops_a_blocked_worker(tmp_path, monkeypatch):
    """A worker that sleeps (blocked, not busy) is not caught by the CPU
    limit; the parent's wall-clock timeout must stop it."""
    monkeypatch.setattr(cp, "RADAR_WORKER_SCRIPT", _stub_worker(tmp_path, """
        import time
        time.sleep(30)
    """))
    monkeypatch.setattr(cp, "RADAR_WORKER_TIMEOUT_SECONDS", 1)
    with pytest.raises(ValueError, match="longer than 1 s"):
        cp.extract_values_from_bytes(b"x", points=_one_point())


def test_crash_by_any_signal_is_reported_not_propagated(tmp_path, monkeypatch):
    monkeypatch.setattr(cp, "RADAR_WORKER_SCRIPT", _stub_worker(tmp_path, """
        import os, signal
        os.kill(os.getpid(), signal.SIGABRT)
    """))
    with pytest.raises(ValueError, match=r"crashed the isolated reader \(SIGABRT\)"):
        cp.extract_values_from_bytes(b"x", points=_one_point())


@pytest.mark.parametrize("payload", [
    b"",                                   # nothing
    b"\x05\x00\x00\x00{bad}",              # header is not JSON
    b"\x0f\x00\x00\x00" + b'{"shape":[2,2]}' + b"\x00" * 8,  # raster too short
    b"\x0f\x00\x00\x00" + b'{"shape":[2,2]}' + b"\x00" * 40,  # raster too long
])
def test_malformed_worker_output_is_rejected(tmp_path, monkeypatch, payload):
    monkeypatch.setattr(cp, "RADAR_WORKER_SCRIPT", _stub_worker(tmp_path, f"""
        import sys
        sys.stdout.buffer.write({payload!r})
    """))
    with pytest.raises(ValueError, match="malformed|wrong size"):
        cp.extract_values_from_bytes(b"x", points=_one_point())


def test_worker_resource_limits_are_real():
    """The limits are applied by the worker itself; prove they bite."""
    code = textwrap.dedent(f"""
        import sys
        sys.path.insert(0, {str(PKG / 'clients')!r})
        import radar_hdf5_worker as w
        w._apply_limits()
        try:
            bytearray(1024 * 1024 * 1024)
        except MemoryError:
            print("memory-limited")
        try:
            open({os.devnull!r} + "x", "wb")
        except OSError:
            pass
        import resource
        print(resource.getrlimit(resource.RLIMIT_CPU)[0], resource.getrlimit(resource.RLIMIT_FSIZE)[0])
    """)
    out = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=60)
    assert "memory-limited" in out.stdout
    assert f"{worker.MAX_CPU_SECONDS} 0" in out.stdout


def test_worker_environment_and_arguments(monkeypatch):
    """Fixed argv with -I, no shell, a minimal environment without HA's
    variables, no HDF5 plugins, and a timeout."""
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"], seen["kwargs"] = argv, kwargs
        raise subprocess.TimeoutExpired(argv, 1)

    monkeypatch.setenv("SUPERVISOR_TOKEN", "must-not-leak")
    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(ValueError):
        cp.extract_values_from_bytes(b"x", points=_one_point())
    argv, kwargs = seen["argv"], seen["kwargs"]
    assert argv[0] == sys.executable and argv[1] == "-I" and argv[2] == cp.RADAR_WORKER_SCRIPT
    assert kwargs.get("shell") in (None, False)
    assert kwargs["timeout"] == cp.RADAR_WORKER_TIMEOUT_SECONDS
    env = kwargs["env"]
    assert "SUPERVISOR_TOKEN" not in env
    assert env["HDF5_PLUGIN_PRELOAD"] == "::"
    assert set(env) <= {"PATH", "LANG", "OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS",
                        "MKL_NUM_THREADS", "HDF5_PLUGIN_PRELOAD", "HDF5_USE_FILE_LOCKING"}


def test_home_assistant_process_never_parses_hdf5():
    """No h5py in the integration outside the worker, and the worker
    imports nothing from the integration."""
    for path in PKG.rglob("*.py"):
        if path.name == "radar_hdf5_worker.py":
            continue
        code = "\n".join(l for l in path.read_text().splitlines() if not l.lstrip().startswith("#"))
        assert not re.search(r"^\s*(import h5py|from h5py)", code, re.M), path
    worker_src = (PKG / "clients" / "radar_hdf5_worker.py").read_text()
    assert not re.search(r"^\s*from \.", worker_src, re.M)
    assert "swissweather_fusion" not in re.sub(r'""".*?"""', "", worker_src, flags=re.S)


def test_worker_runs_from_the_installed_location_with_isolated_mode():
    """-I drops the script directory and PYTHONPATH; the worker must still
    find h5py and numpy through the path the parent hands it."""
    path = cp._worker_search_path()
    assert path
    for entry in path.split(os.pathsep):
        assert os.path.isdir(entry)


def test_coordinator_uses_the_isolated_path_only():
    src = (PKG / "coordinator.py").read_text()
    assert "self._client.extract_from_bytes" in src
    assert "write_temp_and_extract" not in src
    assert "write_temp_and_extract" not in (PKG / "clients" / "combiprecip.py").read_text()


def test_manifest_requires_h5py_with_current_hdf5():
    manifest = json.loads((PKG / "manifest.json").read_text())
    assert "h5py>=3.16.0" in manifest["requirements"]
    assert tuple(int(x) for x in manifest["version"].split(".")) >= (0, 4, 1)


# ---------------------------------------------------------------------------
# SEC-002: no secrets or coordinates in error sensor states
# ---------------------------------------------------------------------------
LEAKY = [
    ("401, message='Unauthorized', url='https://my.meteoblue.com/packages/basic-1h"
     "?lat=46.9481&lon=7.4474&apikey=AbC123xyz&tz=UTC'", ["AbC123xyz", "46.9481", "7.4474"]),
    ("403, url='https://customer-api.open-meteo.com/v1/forecast?latitude=46.95"
     "&longitude=7.44&hourly=temperature_2m&apikey=K-9_z'", ["K-9_z", "46.95", "7.44"]),
    ("No access_token in SRF token response: {'client_secret': 'S3cr3t', 'x': 1}", ["S3cr3t"]),
    ('{"access_token": "tok.en-123", "expires_in": 3600}', ["tok.en-123"]),
    ("500, url='https://forecast.meteonomiqs.com/v4_0/forecast/46.9481/7.4474/hourly'",
     ["46.9481", "7.4474"]),
    ("url='https://api.srgssr.ch/srf-meteo/v2/forecastpoint/46.9470,7.4400'", ["46.9470", "7.4400"]),
    ("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.abc.def", ["eyJhbGciOiJIUzI1NiJ9"]),
    ("Authorization: Basic dXNlcjpwYXNzd29yZA==", ["dXNlcjpwYXNzd29yZA"]),
]


@pytest.mark.parametrize("text,secrets", LEAKY)
def test_redact_error_text_removes_keys_and_coordinates(text, secrets):
    cleaned = redaction.redact_error_text(text)
    for secret in secrets:
        assert secret not in cleaned, cleaned


@pytest.mark.parametrize("text", [
    "Cannot connect to host api.open-meteo.com:443 ssl:default [Timeout]",
    "CombiPrecip file refused: raster of 46341 x 46341 cells is above the limit",
    "temperature 23.5 humidity 81.2 pressure 1013.25",
    "Open-Meteo rejected the request: Cannot initialize model icon_ch1",
    "HTTP 503",
])
def test_redact_error_text_leaves_ordinary_messages_alone(text):
    assert redaction.redact_error_text(text) == text


def test_health_record_never_stores_the_key():
    """End to end with aiohttp's own exception, as raised by meteoblue on
    a 401 (the case the review reproduced)."""
    import aiohttp
    from yarl import URL

    url = URL("https://my.meteoblue.com/packages/basic-1h?lat=46.9481&lon=7.4474&apikey=FAKEKEY123&tz=UTC")
    info = aiohttp.RequestInfo(url, "GET", {}, url)
    for status in (401, 429, 500):
        err = aiohttp.ClientResponseError(info, (), status=status, message="x")
        assert "FAKEKEY123" in str(err)  # the leak exists at the source
        h = health.SourceHealth()
        kind = h.record_error(err)
        stored = h.last_auth_error if kind == "auth" else h.last_data_error
        assert "FAKEKEY123" not in stored
        assert "46.9481" not in stored and "7.4474" not in stored
        assert str(status) in stored  # still useful


def test_update_failed_messages_never_carry_raw_exception_text():
    """Every UpdateFailed built from an exception goes through a redactor
    (HA logs the message)."""
    src = (PKG / "coordinator.py").read_text()
    for match in re.finditer(r"raise UpdateFailed\((.*?)\)\s*(from|\n)", src, re.S):
        body = match.group(1)
        raw = re.search(r"\{err(![sr])?\}", body) or (
            "str(err)" in body and "redact_error_text(str(err))" not in body)
        if raw:
            pytest.fail(f"raw exception text in UpdateFailed: {body[:120]}")


# ---------------------------------------------------------------------------
# SEC-003: bounded responses
# ---------------------------------------------------------------------------
def _run(coro):
    return asyncio.run(coro)


def test_announced_oversize_body_is_refused_before_reading():
    resp = FakeHTTPResponse(body=b"{}", content_length=http_limits.MAX_API_RESPONSE_BYTES + 1)
    with pytest.raises(http_limits.ResponseTooLarge, match="announces"):
        _run(http_limits.read_json(resp))


def test_streamed_oversize_body_is_cut_off():
    body = b'["' + b"x" * 300 + b'"]'
    with pytest.raises(http_limits.ResponseTooLarge, match="exceeded"):
        _run(http_limits.read_json(FakeHTTPResponse(body=body), limit=100))
    assert _run(http_limits.read_json(FakeHTTPResponse(body=body), limit=len(body))) == ["x" * 300]


def test_read_json_keeps_aiohttps_content_type_rule():
    import aiohttp

    html = FakeHTTPResponse(body=b"<html></html>", content_type="text/html")
    with pytest.raises(aiohttp.ContentTypeError):
        _run(http_limits.read_json(html))
    assert _run(http_limits.read_json(
        FakeHTTPResponse(body=b'{"a": 1}', content_type="text/plain"), content_type=None)) == {"a": 1}
    assert _run(http_limits.read_json(
        FakeHTTPResponse(body=b'{"a": 1}', content_type="application/json; charset=utf-8"))) == {"a": 1}
    assert _run(http_limits.read_json(FakeHTTPResponse(body=b"  "))) is None


def test_read_text_decodes_with_declared_charset():
    resp = FakeHTTPResponse(body="Zürich".encode("latin-1"), content_type="text/plain", charset="latin-1")
    assert _run(http_limits.read_text(resp)) == "Zürich"
    bogus = FakeHTTPResponse(body=b"ok", content_type="text/plain", charset="no-such-codec")
    assert _run(http_limits.read_text(bogus)) == "ok"


def test_no_client_reads_a_response_unbounded():
    """Static guard: resp.json(), resp.text() and resp.read() are gone from
    every client; the radar download and SMN keep their own bounded loops."""
    for path in (PKG / "clients").glob("*.py"):
        code = "\n".join(l for l in path.read_text().splitlines() if not l.lstrip().startswith("#"))
        code = re.sub(r'""".*?"""', "", code, flags=re.S)
        assert not re.search(r"await\s+\w+\.(json|text|read)\(", code), path.name


def test_real_server_oversize_body_does_not_exhaust_memory():
    """A real aiohttp server sends 40 MB of JSON to the real meteoblue
    client. v0.4.0 parsed all of it; v0.4.1 stops after 8 MB."""
    import resource

    import aiohttp
    from aiohttp import web

    from swissweather_fusion.clients import meteoblue

    async def handler(request):
        resp = web.StreamResponse(headers={"Content-Type": "application/json"})
        await resp.prepare(request)
        await resp.write(b'{"data_1h": {"time": [')
        chunk = b'"2026-12-13 00:00",' * 10000
        for _ in range(200):
            await resp.write(chunk)
        await resp.write(b'"x"]}}')
        return resp

    async def main():
        app = web.Application()
        app.router.add_get("/{tail:.*}", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        original = meteoblue.BASE_URL
        meteoblue.BASE_URL = f"http://127.0.0.1:{port}/packages/basic-1h"
        try:
            async with aiohttp.ClientSession() as session:
                client = meteoblue.MeteoblueClient(session, api_key="FAKE")
                with pytest.raises(http_limits.ResponseTooLarge):
                    await client.async_fetch_forecast(latitude=46.9, longitude=7.4)
        finally:
            meteoblue.BASE_URL = original
            await runner.cleanup()

    before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    asyncio.run(main())
    grown_mb = (resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - before) / 1024
    assert grown_mb < 100, f"peak memory grew by {grown_mb:.0f} MB"


# ---------------------------------------------------------------------------
# SEC-004: radar download does not follow redirects
# ---------------------------------------------------------------------------
class _RecordingSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.responses.pop(0)


def _stac_item():
    base = "https://data.geo.admin.ch/ch.meteoschweiz.ogd-radar-precip/20261213-ch"
    return {"id": "20261213-ch", "assets": {
        "cpc2634712004_00060.001.h5": {"href": f"{base}/cpc2634712004_00060.001.h5"}}}


def _client(session):
    client = cp.CombiPrecipClient.__new__(cp.CombiPrecipClient)
    client._session = session
    client._last_asset_quality = None
    client._points = _one_point()
    return client


def test_radar_file_request_disables_redirects():
    session = _RecordingSession([FakeHTTPResponse(body=_stac_item()),
                                 FakeHTTPResponse(body=b"HDF5", content_type="application/x-hdf5")])
    data = _run(_client(session).async_fetch_latest_bytes())
    assert data == b"HDF5"
    file_url, kwargs = session.calls[-1]
    assert file_url.endswith(".h5")
    assert kwargs.get("allow_redirects") is False


def test_radar_redirect_answer_is_a_failed_poll():
    session = _RecordingSession([FakeHTTPResponse(body=_stac_item()),
                                 FakeHTTPResponse(status=302, body=b"", content_type="text/html")])
    with pytest.raises(ValueError, match="HTTP 302"):
        _run(_client(session).async_fetch_latest_bytes())


# ---------------------------------------------------------------------------
# The real MeteoSwiss layout must still be accepted
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("storage", [
    {},                                                         # contiguous
    dict(chunks=(640, 710), compression="gzip", compression_opts=6),  # one block (rhdf5 default)
    dict(chunks=(64, 71), compression="gzip", shuffle=True),
])
def test_real_combiprecip_layout_is_accepted_unchanged(tmp_path, storage):
    """Groups, attribute types and values as recorded from a real file by
    the collector (layout_check.txt, 26 Sep 2026): float64 640 x 710,
    nodata NaN, undetect +inf, byte-string date/time, int32 sizes, the
    real corner coordinates. Every cell must come back identical, and the
    sampled values must follow the v0.3.1 rules."""
    B = np.bytes_
    rng = np.random.default_rng(3)
    raster = rng.gamma(0.3, 2.0, size=(640, 710))
    raster[rng.random((640, 710)) < 0.4] = np.inf
    raster[:20, :] = np.nan
    path = tmp_path / "cpc_real_layout.h5"
    with h5py.File(path, "w") as f:
        f.attrs["Conventions"] = B(b"ODIM_H5/V2_4")
        d = f.create_dataset("dataset1/data1/data", data=raster, **storage)
        d.attrs["CLASS"] = B(b"IMAGE")
        d.attrs["rhdf5-NA.OK"] = np.array([1], dtype="int32")
        f.create_group("dataset1/data1/what").attrs.update({
            "gain": np.float64(1.0), "nodata": np.float64(np.nan), "offset": np.float64(0.0),
            "quantity": B(b"ACRR"), "undetect": np.float64(np.inf)})
        f.create_group("dataset1/what").attrs.update({"prodname": B(b"CHCPCH_00060")})
        f.create_group("how/MeteoSwiss").attrs.update({"Included.raingauges": B(b"ABE," * 277)})
        f.create_group("what").attrs.update({"date": B(b"20260926"), "time": B(b"000000"),
                                             "object": B(b"COMP")})
        f.create_group("where").attrs.update({
            "LL_lat": 43.629, "LL_lon": 3.16878, "UR_lat": 49.3633, "UR_lon": 12.4623,
            "xsize": np.int32(710), "ysize": np.int32(640),
            "xscale": np.float64(1000.0), "yscale": np.float64(1000.0)})
    header, got = cp._run_radar_worker(path.read_bytes())
    assert np.array_equal(got, raster, equal_nan=True)
    assert header["root_what"] == {"date": "20260926", "time": "000000"}
    assert header["data_what"]["nodata"] == "nan" and header["data_what"]["undetect"] == "inf"
    points = cp.build_sampling_points(latitude=46.95, longitude=7.44, bearing_degrees=240.0,
                                      distances_km=(15.0, 35.0, 70.0), labels=("a", "b", "c"))
    values = cp._extract_from_parts(header, got, points=points, quality=0)
    for v in values:
        assert v.valid_at.isoformat() == "2026-09-26T00:00:00+00:00"
        assert v.precip_accum_mm_1h is None or 0.0 <= v.precip_accum_mm_1h <= 400.0


def test_wetteralarm_list_has_room_for_a_country_wide_storm_day():
    """The Swiss-wide alarm list must not be refused on the day it is
    largest. 200 alarms each covering every one of the 6,261 locations
    (about 9 MB, beyond any plausible real day) must still read: the limit
    is 32 MB, not the default 8 MB."""
    from swissweather_fusion.clients import wetteralarm

    pois = json.loads((PKG / "wetteralarm_pois.json").read_text())
    ids = list(range(100000, 100000 + len(pois)))
    alarms = [{"id": i, "priority": 2, "valid_from": "2026-07-01T12:00:00.000Z",
               "valid_to": "2026-07-01T23:00:00.000Z", "poi_ids": ids,
               "de": {"title": "Gewitter", "hint": "x" * 200}} for i in range(200)]
    body = json.dumps({"meteo_alarms": alarms}).encode()
    assert len(body) > http_limits.MAX_API_RESPONSE_BYTES
    session = _RecordingSession([FakeHTTPResponse(body=body, content_type="text/plain")])
    payload = _run(wetteralarm.WetterAlarmClient(session).async_fetch_alarms())
    assert len(payload["meteo_alarms"]) == 200
    assert wetteralarm.WETTERALARM_MAX_RESPONSE_BYTES == 32 * 1024 * 1024
    too_big = FakeHTTPResponse(body=b"{}", content_length=wetteralarm.WETTERALARM_MAX_RESPONSE_BYTES + 1)
    with pytest.raises(http_limits.ResponseTooLarge):
        _run(wetteralarm.WetterAlarmClient(_RecordingSession([too_big])).async_fetch_alarms())
