"""Local server streams a 400 MB JSON body; client reads it with resp.json()
exactly as the JSON clients do. Measures client peak RSS."""
import asyncio, resource, aiohttp
from aiohttp import web
async def handler(req):
    r = web.StreamResponse(headers={"Content-Type": "application/json"}); await r.prepare(req)
    await r.write(b'{"hourly":{"time":['); chunk = b'"2026-12-13T00:00",' * 50000
    for _ in range(400): await r.write(chunk)
    await r.write(b'"x"]}}'); return r
async def main():
    app = web.Application(); app.router.add_get("/", handler)
    run = web.AppRunner(app); await run.setup(); await web.TCPSite(run, "127.0.0.1", 8765).start()
    async with aiohttp.ClientSession() as s, s.get("http://127.0.0.1:8765/") as resp:
        data = await resp.json()
    print("items", len(data["hourly"]["time"]), "peak RSS MB", resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024)
asyncio.run(main())
