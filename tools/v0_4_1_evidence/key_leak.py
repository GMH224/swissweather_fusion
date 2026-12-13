"""Does a meteoblue HTTP error put the API key into the error-sensor text?
Local server answers 401/500; real MeteoblueClient makes the call; the
exception goes through SourceHealth.record_error exactly as the coordinator does."""
import asyncio, sys, logging
import os as _os, sys as _sys
# Usage: SWF_TREE=<unpacked release folder> python3 -I <script> ...
TREE = _os.environ.get("SWF_TREE") or _os.path.abspath(_os.path.join(_os.path.dirname(__file__), "..", ".."))
_sys.path[:0] = [_os.path.join(TREE, "tests"), _os.path.join(TREE, "custom_components"), TREE]
WORK = _os.environ.get("SWF_WORK", _os.path.join(_os.getcwd(), "swf_fuzz_work"))
_os.makedirs(WORK, exist_ok=True)
import conftest
import aiohttp
from aiohttp import web
from swissweather_fusion.clients import meteoblue as mb, open_meteo as om
from swissweather_fusion import health
FAKE = "FAKEKEY_1234567890abcdef"
async def main():
    app = web.Application()
    app.router.add_get("/{tail:.*}", lambda r: web.Response(status=int(r.query.get("st", 401)) if False else 401, text="Unauthorized"))
    run = web.AppRunner(app); await run.setup(); await web.TCPSite(run, "127.0.0.1", 8766).start()
    mb.BASE_URL = "http://127.0.0.1:8766/packages/basic-1h"
    async with aiohttp.ClientSession() as s:
        client = mb.MeteoblueClient(s, api_key=FAKE)
        
        try:
            await client.async_fetch_forecast(latitude=46.9, longitude=7.4)
        except Exception as e:
            h = health.SourceHealth()
            kind = h.record_error(e)
            text = h.last_auth_error if kind == "auth" else h.last_data_error
            print("sensor kind:", kind); print("sensor state:", text[:250]); print("KEY LEAKED:", FAKE in text)
asyncio.run(main())
