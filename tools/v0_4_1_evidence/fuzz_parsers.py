"""Structure-aware mutation fuzzer for every SwissWeather Fusion parser.
Seeds = real arguments captured from the test suite. Reports, per target:
unexpected exception types (with a reproducer), non-finite floats in output,
slow calls."""
import os as _os, sys as _sys
# Usage: SWF_TREE=<unpacked release folder> python3 -I <script> ...
TREE = _os.environ.get("SWF_TREE") or _os.path.abspath(_os.path.join(_os.path.dirname(__file__), "..", ".."))
_sys.path[:0] = [_os.path.join(TREE, "tests"), _os.path.join(TREE, "custom_components"), TREE]
WORK = _os.environ.get("SWF_WORK", _os.path.join(_os.getcwd(), "swf_fuzz_work"))
_os.makedirs(WORK, exist_ok=True)
import conftest  # Home Assistant stubs from the test suite
import logging; logging.disable(logging.CRITICAL)
import copy, importlib, math, pickle, random, sys, time, traceback, collections, json
from datetime import datetime, timezone

sys.setrecursionlimit(3000)
SEEDS = pickle.load(open(_os.path.join(WORK, "seeds.pkl"), "rb"))
N = int(sys.argv[1]) if len(sys.argv) > 1 else 3000
only = sys.argv[2] if len(sys.argv) > 2 else None
rnd = random.Random(1234)

NASTY = [None, True, False, 0, -1, 1, 2**63, -2**63, 10**400 if False else 1e308, -1e308,
         float("nan"), float("inf"), float("-inf"), 1e-320, "", " ", "nan", "NaN", "inf", "-inf",
         "1e309", "null", "0", "-999", "9999", "abc", "\x00", "ä" * 3, "../../etc/passwd",
         "2026-13-45T99:99", "2026-12-13T12:00:00Z", "2026-12-13T12:00", "1e400", [], {}, [None],
         {"a": None}, "x" * 5000, [1.0] * 3, -40.0, 1100.0, 99999.0]


def rand_leaf():
    return copy.deepcopy(rnd.choice(NASTY))


def paths(obj, prefix=()):
    yield prefix
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from paths(v, prefix + (k,))
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            yield from paths(v, prefix + (i,))


def get(obj, p):
    for k in p:
        obj = obj[k]
    return obj


def setp(obj, p, val):
    parent = get(obj, p[:-1])
    if isinstance(parent, tuple):
        return False
    parent[p[-1]] = val
    return True


def mutate_struct(obj):
    obj = copy.deepcopy(obj)
    if isinstance(obj, tuple):
        obj = list(obj)
    for _ in range(rnd.randint(1, 4)):
        ps = [p for p in paths(obj) if p]
        if not ps:
            return rand_leaf() if rnd.random() < .5 else obj
        p = rnd.choice(ps)
        op = rnd.random()
        try:
            parent = get(obj, p[:-1])
            cur = get(obj, p)
            if op < .45:
                setp(obj, p, rand_leaf())
            elif op < .6 and isinstance(parent, dict):
                del parent[p[-1]]
            elif op < .7 and isinstance(parent, list):
                del parent[p[-1]]
            elif op < .8 and isinstance(cur, list) and cur:
                cur.extend(copy.deepcopy(cur[: rnd.randint(1, len(cur))]))  # length mismatch
            elif op < .85 and isinstance(cur, (int, float)) and not isinstance(cur, bool):
                setp(obj, p, rnd.choice([cur * 1e6, -cur, cur + 0.5, str(cur), float("nan")]))
            elif op < .9 and isinstance(cur, str):
                setp(obj, p, rnd.choice([cur[: len(cur) // 2], cur + "Z", cur.upper(), cur * 50, "", cur.replace("-", "/")]))
            elif op < .95:
                setp(obj, p, rnd.choice([[cur], {"x": cur}, str(cur)]))
            else:
                setp(obj, p, None)
        except Exception:
            pass
    return obj


def mutate_text(s):
    b = bytearray(s.encode() if isinstance(s, str) else s)
    for _ in range(rnd.randint(1, 8)):
        if not b:
            break
        op = rnd.random()
        i = rnd.randrange(len(b))
        if op < .3:
            b[i] = rnd.randrange(256)
        elif op < .5:
            del b[i : i + rnd.randint(1, 20)]
        elif op < .7:
            b[i:i] = rnd.choice([b";", b"\n", b'"', b"nan", b"-inf", b"1e400", b";;;;", b"\r\n", b"\x00", b"9" * 40])
        elif op < .85:
            j = rnd.randrange(len(b)); b[i:i] = b[j : j + rnd.randint(1, 200)]
        else:
            # duplicate a line
            lines = bytes(b).split(b"\n")
            if lines:
                k = rnd.randrange(len(lines)); lines.insert(k, lines[k]); b = bytearray(b"\n".join(lines))
    return bytes(b).decode("utf-8", "replace") if isinstance(s, str) else bytes(b)


def mutate_arg(a):
    if isinstance(a, (str, bytes)) and len(a) > 20:
        return mutate_text(a)
    if isinstance(a, (dict, list, tuple)):
        return mutate_struct(a)
    return a


def nonfinite(o, depth=0):
    if depth > 50:
        return False
    if isinstance(o, float):
        return not math.isfinite(o)
    if isinstance(o, dict):
        return any(nonfinite(v, depth + 1) for v in o.values())
    if isinstance(o, (list, tuple, set)):
        return any(nonfinite(v, depth + 1) for v in o)
    if hasattr(o, "__dict__") and not isinstance(o, type):
        return any(nonfinite(v, depth + 1) for v in vars(o).values())
    if hasattr(o, "__slots__"):
        return any(nonfinite(getattr(o, s, None), depth + 1) for s in o.__slots__)
    return False


def short(x, n=300):
    try:
        s = json.dumps(x, default=str)
    except Exception:
        s = repr(x)
    return s[:n]


report = {}
for key, seeds in SEEDS.items():
    if only and only not in key:
        continue
    mod, name = key.rsplit(".", 1)
    fn = getattr(importlib.import_module(mod), name)
    excs = collections.Counter(); ex_sample = {}; nf = 0; nf_sample = None; slow = 0; maxt = 0
    for it in range(N):
        a, kw = rnd.choice(seeds)
        a = list(a)
        idx = [i for i, x in enumerate(a) if isinstance(x, (dict, list, tuple, str, bytes))]
        if idx:
            i = rnd.choice(idx)
            a[i] = mutate_arg(a[i])
            if rnd.random() < .05:
                a[i] = rand_leaf()
        t0 = time.perf_counter()
        try:
            out = fn(*a, **kw)
            if nonfinite(out):
                nf += 1; nf_sample = nf_sample or (short(a[idx[0]] if idx else a), short(out))
        except Exception as e:
            tb = traceback.extract_tb(e.__traceback__)[-1]
            sig = f"{type(e).__name__} @ {tb.filename.split('/')[-1]}:{tb.lineno}"
            excs[sig] += 1
            ex_sample.setdefault(sig, (str(e)[:150], short(a[i] if idx else a)))
        dt = time.perf_counter() - t0
        maxt = max(maxt, dt); slow += dt > 0.5
    report[key] = dict(exc=dict(excs), samples=ex_sample, nonfinite=nf, nf_sample=nf_sample, slow=slow, maxt=round(maxt, 3))
    print(f"\n## {key}: nonfinite_out={nf} slow={slow} max={maxt:.3f}s")
    for s, c in excs.most_common():
        print(f"   {c:5d}  {s}  | {ex_sample[s][0][:110]}")
    if nf_sample:
        print("   NF sample out:", nf_sample[1][:200])
pickle.dump(report, open(_os.path.join(WORK, "report.pkl"), "wb"))
