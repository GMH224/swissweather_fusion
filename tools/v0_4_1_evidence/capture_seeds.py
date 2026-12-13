"""pytest plugin: record the real arguments every parser receives during the
test suite, as seeds for fuzzing. Writes $SWF_WORK/seeds.pkl.
Use: SWF_WORK=... python3 -m pytest -p capture_seeds (with this folder on PYTHONPATH)."""
import copy, functools, importlib, os, pickle

TARGETS = {
    "swissweather_fusion.clients.open_meteo": ["parse_forecast_response", "parse_elevation_response",
                                               "extract_error_reason", "parse_metadata_response"],
    "swissweather_fusion.clients.meteoblue": ["parse_forecast_response"],
    "swissweather_fusion.clients.meteonomiqs": ["parse_nowcast_response", "parse_hourly_forecast"],
    "swissweather_fusion.clients.srf": ["parse_forecast_response", "parse_forecastpoint_response",
                                        "parse_geolocation_response", "parse_token_response",
                                        "parse_srf_error_detail"],
    "swissweather_fusion.clients.wetteralarm": ["parse_all_alarms", "parse_alarms_response"],
    "swissweather_fusion.clients.meteoswiss_smn": ["decode", "parse_stations", "parse_parameters",
                                                   "parse_latest", "parse_records", "header_has"],
    "swissweather_fusion.clients.combiprecip": ["parse_cpc_filename", "parse_stac_items_response"],
    "swissweather_fusion.provider_validation": ["validate_forecast_rows", "validate_forecast_value"],
}
SEEDS = {}


def _wrap(key, fn):
    @functools.wraps(fn)
    def inner(*a, **kw):
        lst = SEEDS.setdefault(key, [])
        if len(lst) < 60:
            try:
                lst.append((copy.deepcopy(a), copy.deepcopy(kw)))
            except Exception:
                pass
        return fn(*a, **kw)
    return inner


def pytest_configure(config):
    for mod, names in TARGETS.items():
        m = importlib.import_module(mod)
        for n in names:
            setattr(m, n, _wrap(f"{mod}.{n}", getattr(m, n)))


def pytest_unconfigure(config):
    os.makedirs(os.path.dirname(os.path.join(os.environ.get("SWF_WORK", os.path.join(os.getcwd(), "swf_fuzz_work")), "seeds.pkl")), exist_ok=True)
    with open(os.path.join(os.environ.get("SWF_WORK", os.path.join(os.getcwd(), "swf_fuzz_work")), "seeds.pkl"), "wb") as fh:
        pickle.dump(SEEDS, fh)
    print("\nseeds:", {k.split(".")[-2] + "." + k.split(".")[-1]: len(v) for k, v in SEEDS.items()})
