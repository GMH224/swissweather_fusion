"""Check the v0.4.1 radar reader against the newest real CombiPrecip file.

Run on any machine with internet access, Python 3, numpy and h5py (for
example the collector VM). It does not need Home Assistant or the rest of
the integration:

    python3 -I check_real_radar.py /path/to/swissweather-fusion-v0.4.1
    python3 -I check_real_radar.py /path/to/release  some_cpc_file.h5   (offline)

What it does:
  1. Finds the newest 60-minute CombiPrecip file in MeteoSwiss's STAC
     catalogue (today's item, else yesterday's) and downloads it.
  2. Runs custom_components/swissweather_fusion/clients/radar_hdf5_worker.py
     on it exactly as the integration does (same arguments, environment
     and limits).
  3. Reads the same file directly with h5py and compares the raster cell by
     cell, and prints the storage layout the worker's checks have to accept.

Prints PASS or FAIL with the reason. Writes nothing except the downloaded
file, into a temporary folder that is removed afterwards.
"""
import datetime as dt
import importlib.util
import json
import os
import re
import struct
import subprocess
import sys
import tempfile
import urllib.request

STAC = ("https://data.geo.admin.ch/api/stac/v1/collections/"
        "ch.meteoschweiz.ogd-radar-precip/items/{day}-ch")
NAME = re.compile(r"cpc(\d{2})(\d{3})(\d{2})(\d{2})(\d)_00060\.(\d)01\.h5$", re.I)


def newest_file_url():
    today = dt.datetime.now(dt.timezone.utc).date()
    for day in (today, today - dt.timedelta(days=1)):
        try:
            with urllib.request.urlopen(STAC.format(day=day.strftime("%Y%m%d")), timeout=30) as r:
                item = json.load(r)
        except Exception as err:  # noqa: BLE001
            print(f"  catalogue {day}: {err}")
            continue
        hrefs = [a["href"] for a in item.get("assets", {}).values()
                 if NAME.search(a.get("href", "").rsplit("/", 1)[-1])]
        if hrefs:
            return sorted(hrefs, key=lambda h: h.rsplit("/", 1)[-1].lower())[-1]
    return None


def run_worker(tree, data):
    worker = os.path.join(tree, "custom_components", "swissweather_fusion",
                          "clients", "radar_hdf5_worker.py")
    paths = []
    for name in ("h5py", "numpy"):
        spec = importlib.util.find_spec(name)
        parent = os.path.dirname(list(spec.submodule_search_locations)[0])
        if parent not in paths:
            paths.append(parent)
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8",
           "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1", "MKL_NUM_THREADS": "1",
           "HDF5_PLUGIN_PRELOAD": "::", "HDF5_USE_FILE_LOCKING": "FALSE"}
    t0 = dt.datetime.now()
    proc = subprocess.run([sys.executable, "-I", worker, os.pathsep.join(paths)],
                          input=data, capture_output=True, timeout=25, env=env, check=False)
    seconds = (dt.datetime.now() - t0).total_seconds()
    return proc, seconds


def main():
    if len(sys.argv) not in (2, 3):
        print(__doc__)
        return 2
    tree = os.path.abspath(sys.argv[1])
    local = sys.argv[2] if len(sys.argv) == 3 else None
    import h5py
    import numpy as np

    print(f"python {sys.version.split()[0]}, h5py {h5py.__version__}, "
          f"HDF5 {h5py.version.hdf5_version}, numpy {np.__version__}")
    if local:
        print("file:", local)
        with open(local, "rb") as fh:
            data = fh.read()
    else:
        url = newest_file_url()
        if not url:
            print("FAIL: no CombiPrecip file found in the catalogue")
            return 1
        print("file:", url.rsplit("/", 1)[-1])
        with urllib.request.urlopen(url, timeout=60) as r:
            data = r.read()
    print(f"size: {len(data) / 1e6:.2f} MB")

    proc, seconds = run_worker(tree, data)
    if proc.returncode != 0:
        print(f"FAIL: worker exit {proc.returncode}: {proc.stderr.decode(errors='replace')[:300]}")
        return 1
    out = proc.stdout
    (n,) = struct.unpack("<I", out[:4])
    header = json.loads(out[4:4 + n])
    rows, cols = header["shape"]
    raster = np.frombuffer(out[4 + n:], dtype="<f8").reshape(rows, cols)
    print(f"worker: {seconds:.2f} s, header {json.dumps(header)}")

    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "cpc.h5")
        with open(path, "wb") as fh:
            fh.write(data)
        with h5py.File(path, "r") as f:
            ds = f["dataset1/data1/data"]
            plist = ds.id.get_create_plist()
            filters = [plist.get_filter(i)[0] for i in range(plist.get_nfilters())]
            print(f"storage: dtype {ds.dtype}, shape {ds.shape}, chunks {ds.chunks}, "
                  f"filters {filters}, external {ds.external}, virtual {ds.is_virtual}")
            direct = np.asarray(ds[()], dtype="<f8")
    if not np.array_equal(direct, raster, equal_nan=True):
        print("FAIL: worker raster differs from a direct read")
        return 1
    finite = np.isfinite(raster)
    print(f"cells: {raster.size}, finite {int(finite.sum())}, "
          f"max {float(raster[finite].max()) if finite.any() else 'n/a'} mm")
    print("PASS: the v0.4.1 reader accepts the real file and returns it unchanged")
    return 0


if __name__ == "__main__":
    sys.exit(main())
