"""Real CombiPrecip fields from the collector archive (swf_data/radar/cpc,
300 x 300 crops), re-wrapped in the recorded ODIM layout and sampled at 20
random points each. Run once per release tree, then compare the pickles:

    python3 -I radar_real_fields.py <v0.4.0 tree> r40.pkl
    python3 -I radar_real_fields.py <v0.4.1 tree> r41.pkl

Run from the folder that contains swf_data/ (needs h5py, numpy, pyproj)."""
import sys, glob, pickle, logging, os, tempfile
tree = sys.argv[1]
sys.path[:0] = [f"{tree}/tests", f"{tree}/custom_components"]
import conftest
logging.disable(logging.CRITICAL)
import h5py, numpy as np
from pyproj import Transformer
from swissweather_fusion.clients import combiprecip as cp
to_wgs = Transformer.from_crs("EPSG:2056", "EPSG:4326", always_xy=True)
files = sorted(glob.glob("swf_data/radar/cpc/2026/10/0*/*.h5"))
rng = np.random.default_rng(11)
out = []
tmp = tempfile.mkdtemp()
for path in files:
    with h5py.File(path, "r") as g:
        raw = g["raw"][()]; E = g["E"][()]; N = g["N"][()]
        t = g.attrs["odim_time"]
    # pixel centres -> outer edges (1 km cells); north at row 0 as in ODIM
    e0, e1 = E.min() - 500, E.max() + 500; n0, n1 = N.min() - 500, N.max() + 500
    if N[0] < N[-1]:
        raw = raw[::-1]
    if E[0] > E[-1]:
        raw = raw[:, ::-1]
    ll_lon, ll_lat = to_wgs.transform(e0, n0); ur_lon, ur_lat = to_wgs.transform(e1, n1)
    odim = os.path.join(tmp, "f.h5")
    with h5py.File(odim, "w") as f:
        f.create_dataset("dataset1/data1/data", data=raw, chunks=raw.shape, compression="gzip")
        f.create_group("dataset1/data1/what").attrs.update({"gain": 1.0, "offset": 0.0, "nodata": np.nan, "undetect": np.inf})
        f.create_group("what").attrs.update({"date": np.bytes_(t[:8].encode()), "time": np.bytes_(t[8:14].encode())})
        f.create_group("where").attrs.update({"LL_lon": ll_lon, "LL_lat": ll_lat, "UR_lon": ur_lon, "UR_lat": ur_lat,
                                              "xsize": np.int32(raw.shape[1]), "ysize": np.int32(raw.shape[0])})
    pts = []
    for i in range(20):
        e = e0 + 2000 + rng.random() * (e1 - e0 - 4000); n = n0 + 2000 + rng.random() * (n1 - n0 - 4000)
        pts.append(cp.SamplingPoint(label=str(i), latitude=0.0, longitude=0.0, easting=e, northing=n))
    vals = cp.extract_values_at_points(hdf5_path=odim, points=pts, quality=9)
    out.append([(v.precip_accum_mm_1h, v.valid_at.isoformat()) for v in vals])
pickle.dump(out, open(sys.argv[2], "wb"))
print(len(files), "files")
