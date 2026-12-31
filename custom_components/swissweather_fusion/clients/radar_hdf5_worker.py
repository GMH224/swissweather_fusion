"""Isolated reader for CombiPrecip HDF5 files. Runs as a separate process.

v0.4.1 (SWF-SEC-001). **Never import this module from Home Assistant.**
combiprecip.py starts it as a child process:

    python -I radar_hdf5_worker.py <site-dir>   (file bytes on stdin)

**Why a separate process.** The radar file comes from the network and is
parsed by libhdf5, a C library. The v0.4.0 security review (13 Dec 2026)
corrupted a valid radar file at random 20,000 times and fed each one to the
v0.4.0 code. A 2-byte change caused a segmentation fault, which would
take down the whole Home Assistant process, not just this integration. Two
others sent libhdf5 into an endless loop at 100 % CPU that no Python
timeout can interrupt, because the loop never returns to Python. A
deliberately built 2 MB file needed 2.2 GB of memory to read one pixel,
and a file can make libhdf5 read other files on the host. None of this is
fixable from Python while the parse runs inside Home Assistant. In a child
process each one costs a single failed radar poll:

  * crash        -> only this process dies; the parent reports it.
  * endless loop -> RLIMIT_CPU ends it here; the parent also kills it after
                    a wall-clock timeout.
  * memory bomb  -> RLIMIT_AS turns it into an allocation failure here.
  * file escape  -> structural checks below refuse external storage,
                    external or soft links and virtual datasets before any
                    data is read.

**What crosses back to Home Assistant.** Only plain numbers and short
strings: a JSON header (the handful of metadata fields combiprecip.py uses)
followed by the raster as little-endian float64. Nothing from the file
reaches the parent as an HDF5 object.

**Design rules for this file.**
  * No imports from the integration package. It must run with nothing
    but the standard library, numpy and h5py.
  * Read only what combiprecip.py needs. Every additional field read is
    more libhdf5 code reached by untrusted bytes.
  * Exit codes are the protocol. The parent maps them to error messages
    and never trusts anything on stdout unless the exit code is 0.
"""
import io
import json
import math
import os
import resource
import struct
import sys

# Limits. The real CombiPrecip raster is 640 x 710 (454,400 cells, about
# 3.6 MB as float64), so these leave a wide margin without letting a
# file allocate gigabytes.
MAX_INPUT_BYTES = 64 * 1024 * 1024          # same as MAX_RADAR_DOWNLOAD_BYTES
MAX_RASTER_CELLS = 4 * 1024 * 1024          # 2048 x 2048
MAX_CHUNK_BYTES = 16 * 1024 * 1024          # one compressed block, uncompressed
MAX_ADDRESS_SPACE = 768 * 1024 * 1024       # whole process, incl. ~140 MB baseline
MAX_CPU_SECONDS = 15
MAX_ATTR_STRING = 64

# HDF5's own built-in filters: deflate, shuffle, fletcher32, szip, nbit,
# scaleoffset. Anything else would need an external plugin, which is
# disabled by the parent's environment anyway; refusing it here makes the
# error explicit instead of a failed read.
ALLOWED_FILTERS = {1, 2, 3, 4, 5, 6}

EXIT_OK = 0
EXIT_REJECTED = 3      # file is structurally unacceptable (message on stderr)
EXIT_UNREADABLE = 4    # libhdf5 or the data raised an error
EXIT_RESOURCE = 5      # memory limit reached

# (group path, attribute) pairs read, and nothing else.
_WHERE = ("xsize", "ysize", "LL_lon", "LL_lat", "UR_lon", "UR_lat")
_DATA_WHAT = ("gain", "offset", "nodata", "undetect")
_ROOT_WHAT = ("date", "time")


def _apply_limits() -> None:
    resource.setrlimit(resource.RLIMIT_AS, (MAX_ADDRESS_SPACE, MAX_ADDRESS_SPACE))
    resource.setrlimit(resource.RLIMIT_CPU, (MAX_CPU_SECONDS, MAX_CPU_SECONDS))
    # The worker writes nothing to disk.
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


class Rejected(Exception):
    """The file is refused for a stated, structural reason."""


def _plain(value):
    """Reduce an attribute to a JSON-safe scalar, or None.

    Arrays of one element are unwrapped (ODIM writers differ on this);
    anything larger is not a value this integration reads and becomes
    None, which the parent already handles as "attribute missing".
    """
    import numpy as np

    if isinstance(value, np.ndarray):
        if value.size != 1:
            return None
        value = value.reshape(()).item()
    elif isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, bytes):
        value = value[:MAX_ATTR_STRING].decode("utf-8", "replace")
    if isinstance(value, str):
        return value[:MAX_ATTR_STRING]
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        # Non-finite values are passed as strings so the JSON stays
        # strict; the parent's float() turns them back and then rejects
        # them exactly as before.
        return value if math.isfinite(value) else repr(value)
    return None


def _hard_member(group, name: str, h5py):
    link = group.get(name, getlink=True)
    if link is None:
        raise Rejected(f"missing /{name}")
    if not isinstance(link, h5py.HardLink):
        raise Rejected(f"/{name} is a {type(link).__name__}, not stored in this file")
    return group[name]


def _attrs(obj, names):
    out = {}
    for name in names:
        if name in obj.attrs:
            out[name] = _plain(obj.attrs[name])
    return out


def read(data: bytes):
    import h5py
    import numpy as np

    with h5py.File(io.BytesIO(data), "r") as f:
        where = _hard_member(f, "where", h5py)
        root_what = _hard_member(f, "what", h5py)
        dataset1 = _hard_member(f, "dataset1", h5py)
        data1 = _hard_member(dataset1, "data1", h5py)
        data_what = _hard_member(data1, "what", h5py)
        raster = _hard_member(data1, "data", h5py)

        if not isinstance(raster, h5py.Dataset):
            raise Rejected("/dataset1/data1/data is not a dataset")
        if raster.is_virtual:
            raise Rejected("raster is a virtual dataset")
        if raster.external:
            raise Rejected("raster is stored outside the file")
        if raster.ndim != 2:
            raise Rejected(f"raster is not 2-D (shape {raster.shape})")
        if raster.dtype.kind not in "uif" or raster.dtype.itemsize > 8:
            raise Rejected(f"raster type {raster.dtype} is not numeric")
        rows, cols = (int(n) for n in raster.shape)
        if rows * cols > MAX_RASTER_CELLS:
            raise Rejected(f"raster of {rows} x {cols} cells is above the limit")
        if raster.chunks is not None:
            chunk_bytes = raster.dtype.itemsize
            for n in raster.chunks:
                chunk_bytes *= int(n)
            if chunk_bytes > MAX_CHUNK_BYTES:
                raise Rejected(f"compressed block of {chunk_bytes} bytes is above the limit")
        plist = raster.id.get_create_plist()
        for i in range(plist.get_nfilters()):
            filter_id = plist.get_filter(i)[0]
            if filter_id not in ALLOWED_FILTERS:
                raise Rejected(f"raster uses unsupported filter {filter_id}")

        header = {
            "where": _attrs(where, _WHERE),
            "root_what": _attrs(root_what, _ROOT_WHAT),
            "data_what": _attrs(data_what, _DATA_WHAT),
            "shape": [rows, cols],
            # v0.4.2 (SWF-042-004): which libraries actually read the file.
            # The HDF5 C library comes with whichever h5py build Home
            # Assistant installed, so only this process knows it.
            "libraries": {
                "h5py": str(h5py.version.version),
                "hdf5": str(h5py.version.hdf5_version),
            },
        }
        values = np.asarray(raster[()], dtype="<f8")
    return header, values.tobytes()


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1]:
        # The parent passes the directories h5py and numpy are installed
        # in, because -I leaves out anything Home Assistant added to its
        # own path.
        for entry in reversed(sys.argv[1].split(os.pathsep)):
            if entry and entry not in sys.path:
                sys.path.insert(0, entry)
    _apply_limits()
    data = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
    if len(data) > MAX_INPUT_BYTES:
        sys.stderr.write("input above the size limit")
        return EXIT_REJECTED
    try:
        header, raw = read(data)
    except Rejected as err:
        sys.stderr.write(str(err)[:200])
        return EXIT_REJECTED
    except MemoryError:
        sys.stderr.write("memory limit reached")
        return EXIT_RESOURCE
    except Exception as err:  # noqa: BLE001 - reported, never trusted
        sys.stderr.write(f"{type(err).__name__}: {str(err)[:200]}")
        return EXIT_UNREADABLE
    encoded = json.dumps(header, allow_nan=False).encode()
    out = sys.stdout.buffer
    out.write(struct.pack("<I", len(encoded)))
    out.write(encoded)
    out.write(raw)
    out.flush()
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
