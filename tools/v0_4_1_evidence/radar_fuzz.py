"""Regression fuzz of the v0.4.1 radar path: the same deterministic
mutations as the v0.4.0 campaign, through CombiPrecipClient.extract_from_bytes.
Pass criterion: this (parent) process never dies, never hangs, and every
failure is a ValueError (one failed poll)."""
import sys, random, collections, time, logging
import os as _os, sys as _sys
# Usage: SWF_TREE=<unpacked release folder> python3 -I <script> ...
TREE = _os.environ.get("SWF_TREE") or _os.path.abspath(_os.path.join(_os.path.dirname(__file__), "..", ".."))
_sys.path[:0] = [_os.path.join(TREE, "tests"), _os.path.join(TREE, "custom_components"), TREE]
WORK = _os.environ.get("SWF_WORK", _os.path.join(_os.getcwd(), "swf_fuzz_work"))
_os.makedirs(WORK, exist_ok=True)
import conftest
logging.disable(logging.CRITICAL)
from swissweather_fusion.clients import combiprecip as cp
INTER = [b"\x00\x00\x00\x00", b"\xff\xff\xff\xff", b"\xff\xff\xff\xff\xff\xff\xff\xff", b"\x7f\xff\xff\xff", b"\x80\x00\x00\x00", b"\x01"]
def mutate(r, b):
    b = bytearray(b)
    for _ in range(r.choice([1, 1, 2, 4, 8, 32])):
        if len(b) < 2: break
        op = r.random(); i = r.randrange(len(b))
        if op < .5: b[i] ^= 1 << r.randrange(8)
        elif op < .7: b[i] = r.randrange(256)
        elif op < .9: v = r.choice(INTER); b[i:i + len(v)] = v
        elif op < .95: del b[i:i + r.randint(1, 64)]
        else: b = b[: r.randrange(len(b))] or b
    return bytes(b)
seed, start, stop = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
iters = list(range(start, stop)) + [int(x) for x in sys.argv[4:]]
SEED = open(seed, "rb").read()
lat = 47.25; lon = 7.35; e, n = cp.wgs84_to_lv95(latitude=lat, longitude=lon)
client = cp.CombiPrecipClient.__new__(cp.CombiPrecipClient)
client._points = [cp.SamplingPoint(label="t", latitude=lat, longitude=lon, easting=e, northing=n)]
client._last_asset_quality = 0
out = collections.Counter(); bad = []; slowest = 0; t0 = time.time()
for it in iters:
    data = mutate(random.Random(it), SEED)
    t = time.time()
    try:
        r = client.extract_from_bytes(data); out["ok"] += 1
        v = r[0].precip_accum_mm_1h
        if v is not None and not (0 <= v <= 400): bad.append((it, "value", v))
    except ValueError as ex:
        msg = str(ex)
        key = ("crash " + msg.split("(")[1].split(")")[0]) if "crashed" in msg else "cpu-limit" if "CPU time" in msg else \
              "timeout" if "longer than" in msg else msg.split(":")[0][:40]
        out[key] += 1
    except BaseException as ex:
        bad.append((it, type(ex).__name__, str(ex)[:80]))
    slowest = max(slowest, time.time() - t)
print(seed, f"{len(iters)} cases in {time.time()-t0:.0f}s", dict(out), "slowest %.1fs" % slowest, "NON-ValueError:", bad[:10], flush=True)
