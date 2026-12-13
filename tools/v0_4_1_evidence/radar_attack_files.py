"""Build hostile-but-valid HDF5 radar products. Each is a well-formed ODIM
file whose /dataset1/data1/data is crafted. The sampling point lands on
pixel (2,3) as in the test suite fixture."""
import h5py, numpy as np, os, sys
OUT = os.environ.get("SWF_WORK", os.path.join(os.getcwd(), "swf_fuzz_work"))
os.makedirs(OUT, exist_ok=True)

def base(f, xs, ys):
    w = f.create_group("where")
    w.attrs.update(dict(xsize=xs, ysize=ys, LL_lon=7.0, LL_lat=46.5, UR_lon=8.0, UR_lat=47.5))
    r = f.create_group("what"); r.attrs["date"] = "20260725"; r.attrs["time"] = "120000"
    d1 = f.create_group("dataset1").create_group("data1")
    wh = d1.create_group("what"); wh.attrs.update(dict(gain=1.0, offset=0.0, nodata=-999.0, undetect=-1.0))
    return d1

# 1. decompression bomb: one ~2 GiB chunk of zeros, gzip 9 -> small file
def bomb(n=46341):  # n*n bytes ~ 2.0 GiB uint8 (under the 4 GiB HDF5 chunk cap)
    p = f"{OUT}/bomb.h5"
    with h5py.File(p, "w") as f:
        d1 = base(f, n, n)
        ds = d1.create_dataset("data", shape=(n, n), dtype="uint8", chunks=(n, n), compression="gzip", compression_opts=9, fillvalue=0)
        # write the single chunk directly, compressed, without ever holding it uncompressed
        import zlib
        co = zlib.compressobj(9); step = 1 << 26; total = n * n; out = []
        z = bytes(step); done = 0
        while done < total:
            k = min(step, total - done); out.append(co.compress(z[:k])); done += k
        out.append(co.flush())
        ds.id.write_direct_chunk((0, 0), b"".join(out))
    return p

# 2. external raw storage pointing at a host file
def external(target=os.path.join(OUT, "pretend_secret.txt")):
    open(target, "wb").write(bytes(range(100)))
    p = f"{OUT}/external.h5"
    with h5py.File(p, "w") as f:
        d1 = base(f, 10, 10)
        d1.create_dataset("data", shape=(10, 10), dtype="uint8", external=[(target, 0, 100)])
    return p

# 3. external link (dataset1 -> another file's group)
def extlink():
    other = f"{OUT}/other.h5"
    with h5py.File(other, "w") as g:
        d1 = base(g, 10, 10); arr = np.zeros((10, 10), "f4"); arr[2, 3] = 7.0; d1.create_dataset("data", data=arr)
    p = f"{OUT}/extlink.h5"
    with h5py.File(p, "w") as f:
        w = f.create_group("where"); w.attrs.update(dict(xsize=10, ysize=10, LL_lon=7.0, LL_lat=46.5, UR_lon=8.0, UR_lat=47.5))
        r = f.create_group("what"); r.attrs["date"] = "20260725"; r.attrs["time"] = "120000"
        f["dataset1"] = h5py.ExternalLink(other, "/dataset1")
    return p

# 4. virtual dataset mapping into another file
def vds():
    src = f"{OUT}/vsrc.h5"
    with h5py.File(src, "w") as g:
        arr = np.zeros((10, 10), "f4"); arr[2, 3] = 9.0; g.create_dataset("x", data=arr)
    p = f"{OUT}/vds.h5"
    with h5py.File(p, "w") as f:
        d1 = base(f, 10, 10)
        lay = h5py.VirtualLayout(shape=(10, 10), dtype="f4"); lay[:] = h5py.VirtualSource(src, "x", shape=(10, 10))
        d1.create_virtual_dataset("data", lay)
    return p

# 5. self-referencing soft link loop
def loop():
    p = f"{OUT}/loop.h5"
    with h5py.File(p, "w") as f:
        w = f.create_group("where"); w.attrs.update(dict(xsize=10, ysize=10, LL_lon=7.0, LL_lat=46.5, UR_lon=8.0, UR_lat=47.5))
        r = f.create_group("what"); r.attrs["date"] = "20260725"; r.attrs["time"] = "120000"
        f["dataset1"] = h5py.SoftLink("/dataset1")
    return p

# 6. huge attribute string (date) and huge object counts
def bigattr():
    p = f"{OUT}/bigattr.h5"
    with h5py.File(p, "w") as f:
        d1 = base(f, 10, 10); d1.create_dataset("data", data=np.zeros((10, 10), "f4"))
        f["what"].attrs["date"] = np.zeros(30_000_000, "f8")  # 240 MB attr? stored compact/dense
    return p

# 7. valid seed for random mutation
def seed():
    p = f"{OUT}/seed.h5"
    with h5py.File(p, "w") as f:
        d1 = base(f, 710, 640)
        arr = (np.random.default_rng(1).random((640, 710)) * 5).astype("f4")
        d1.create_dataset("data", data=arr, chunks=(64, 71), compression="gzip", shuffle=True)
    return p

for fn in sys.argv[1:]:
    try:
        p = globals()[fn]()
        print(fn, p, os.path.getsize(p), "bytes")
    except Exception as e:
        print(fn, "BUILD FAILED", type(e).__name__, e)
