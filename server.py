"""Invisible Pollution Source Tracker - backend.
Run: uvicorn server:app --reload
Env (optional): FIRMS_MAP_KEY, CDSE_CLIENT_ID, CDSE_CLIENT_SECRET
"""
import asyncio, csv, datetime as dt, io, math, os, time
import httpx
from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel
from typing import List, Optional

app = FastAPI(title="Pollution Source Tracker")
HERE = os.path.dirname(os.path.abspath(__file__))
_cache = {}

W = {  # how strongly each source type emits each pollutant (0-1)
    "NO2":  {"industrial": .7, "boiler": .9, "traffic": 1,  "burn": .5},
    "PM25": {"industrial": .6, "boiler": .8, "traffic": .6, "burn": 1},
    "CO":   {"industrial": .3, "boiler": .5, "traffic": .9, "burn": 1},
    "SO2":  {"industrial": .8, "boiler": 1,  "traffic": .2, "burn": .4},
}
OVERPASS = ["https://overpass-api.de/api/interpreter", "https://overpass.kumi.systems/api/interpreter",
            "https://overpass.private.coffee/api/interpreter"]
TOKEN_URL = "https://identity.dataspace.copernicus.eu/auth/realms/CDSE/protocol/openid-connect/token"
STATS_URL = "https://sh.dataspace.copernicus.eu/api/v1/statistics"


def cget(k, ttl):
    v = _cache.get(k)
    return v[1] if v and time.time() - v[0] < ttl else None


def cput(k, val):
    _cache[k] = (time.time(), val)
    return val


def km(lat0, lon0, lat, lon):
    return (lon - lon0) * 111.32 * math.cos(math.radians(lat0)), (lat - lat0) * 110.57


def score(s, lat, lon, wd, ws, pol):
    """Source->hotspot must line up with the downwind direction, and nearer is stronger."""
    r = math.radians(wd)
    dx, dy = -math.sin(r), -math.cos(r)           # direction the wind blows towards
    vx, vy = km(s["lat"], s["lon"], lat, lon)     # source -> hotspot
    d = math.hypot(vx, vy) or .05
    ang = math.atan2(dx * vy - dy * vx, dx * vx + dy * vy)
    align = math.exp(-ang * ang / (2 * math.radians(25) ** 2))
    v = W[pol][s["t"]] * align * math.exp(-d / (2 + .4 * ws))
    if s["t"] == "burn":
        v *= min(2, 1 + s.get("frp", 0) / 20)
    return v, d


async def weather(c, lat, lon):
    r = await c.get("https://api.open-meteo.com/v1/forecast", params={
        "latitude": lat, "longitude": lon, "wind_speed_unit": "ms",
        "current": "wind_speed_10m,wind_direction_10m"})
    r.raise_for_status()
    j = r.json()["current"]
    return {"wd": j["wind_direction_10m"], "ws": j["wind_speed_10m"]}


async def airq(c, lat, lon):
    r = await c.get("https://air-quality-api.open-meteo.com/v1/air-quality", params={
        "latitude": lat, "longitude": lon,
        "current": "pm2_5,nitrogen_dioxide,carbon_monoxide,sulphur_dioxide"})
    r.raise_for_status()
    j = r.json()["current"]
    return {"PM25": j["pm2_5"], "NO2": j["nitrogen_dioxide"], "CO": j["carbon_monoxide"], "SO2": j["sulphur_dioxide"]}


async def osm_sources(c, lat, lon):
    k = ("osm", round(lat, 2), round(lon, 2))
    if (v := cget(k, 3600)) is not None:
        return v
    a = f"(around:7000,{lat},{lon})"
    q = ('[out:json][timeout:40];('
         f'nwr["landuse"="industrial"]{a};'
         f'nwr["industrial"]{a};'
         f'nwr["building"="industrial"]{a};'
         f'nwr["man_made"~"^(works|chimney|storage_tank)$"]{a};'
         f'nwr["power"="plant"]{a};'
         f'nwr["craft"~"^(dyer|textile|weaver)$"]{a};'
         f'way["highway"~"^(trunk|primary)$"]{a};'
         ');out center 150;')
    last = None
    for url in OVERPASS * 2:  # try every mirror twice
        try:
            r = await c.post(url, data={"data": q})
            r.raise_for_status()
            out = []
            for e in r.json()["elements"]:
                t = e.get("tags", {})
                p = e.get("center", e)
                if "lat" not in p:
                    continue
                if t.get("highway"):
                    ty = "traffic"
                elif t.get("man_made") in ("chimney", "storage_tank") or t.get("power") == "plant":
                    ty = "boiler"
                else:
                    ty = "industrial"
                nm = t.get("name") or {"traffic": "Road " + t.get("ref", ""),
                                       "boiler": "Chimney / boiler / plant"}.get(ty, "Industrial site")
                out.append({"n": nm.strip(), "t": ty, "lat": p["lat"], "lon": p["lon"]})
            return cput(k, out)
        except Exception as ex:
            last = ex
            await asyncio.sleep(1)
    raise last


async def firms(c, lat, lon):
    key = os.getenv("FIRMS_MAP_KEY")
    if not key:
        return None
    k = ("firms", round(lat, 1), round(lon, 1))
    if (v := cget(k, 1800)) is not None:
        return v
    d = .1
    url = f"https://firms.modaps.eosdis.nasa.gov/api/area/csv/{key}/VIIRS_SNPP_NRT/{lon-d},{lat-d},{lon+d},{lat+d}/2"
    r = await c.get(url)
    r.raise_for_status()
    if not r.text.startswith("latitude"):
        raise RuntimeError("FIRMS rejected the request (check MAP_KEY)")
    out = []
    for row in csv.DictReader(io.StringIO(r.text)):
        frp = float(row.get("frp") or 0)
        out.append({"n": f"Fire detection ({frp:.0f} MW)", "t": "burn", "lat": float(row["latitude"]),
                    "lon": float(row["longitude"]), "frp": frp, "when": row.get("acq_date", "")})
    return cput(k, out)


EVAL = """//VERSION=3
function setup(){return{input:[{bands:["NO2","dataMask"]}],output:[{id:"NO2",bands:1},{id:"dataMask",bands:1}]}}
function evaluatePixel(s){return{NO2:[s.NO2],dataMask:[s.dataMask]}}"""


async def s5p(c, lat, lon):
    cid, sec = os.getenv("CDSE_CLIENT_ID"), os.getenv("CDSE_CLIENT_SECRET")
    if not (cid and sec):
        return None
    k = ("s5p", round(lat, 1), round(lon, 1))
    if (v := cget(k, 10800)) is not None:
        return v
    tr = await c.post(TOKEN_URL, data={"grant_type": "client_credentials", "client_id": cid, "client_secret": sec})
    tr.raise_for_status()
    now = dt.datetime.utcnow()
    d = .05
    body = {
        "input": {"bounds": {"bbox": [lon - d, lat - d, lon + d, lat + d],
                             "properties": {"crs": "http://www.opengis.net/def/crs/EPSG/0/4326"}},
                  "data": [{"type": "sentinel-5p-l2", "processing": {"minQa": 50}}]},
        "aggregation": {"timeRange": {"from": (now - dt.timedelta(days=7)).strftime("%Y-%m-%dT00:00:00Z"),
                                      "to": now.strftime("%Y-%m-%dT%H:%M:%SZ")},
                        "aggregationInterval": {"of": "P1D"}, "evalscript": EVAL, "resx": .05, "resy": .05}}
    r = await c.post(STATS_URL, json=body, headers={"Authorization": "Bearer " + tr.json()["access_token"]})
    r.raise_for_status()
    for it in reversed(r.json().get("data", [])):
        st = it["outputs"]["NO2"]["bands"]["B0"]["stats"]
        try:
            m = float(st["mean"])
        except (TypeError, ValueError):
            continue
        if not math.isnan(m) and st["sampleCount"] > st["noDataCount"]:
            return cput(k, {"no2_umol_m2": round(m * 1e6, 1), "date": it["interval"]["from"][:10]})
    return cput(k, {"no2_umol_m2": None, "date": None})  # cloudy / no overpass


class Req(BaseModel):
    lat: float
    lon: float
    pol: str = "NO2"
    sources: Optional[List[dict]] = None  # factories fetched by the browser


async def _given(x):
    return x


def clean_sources(raw):
    out = []
    for s in raw[:300]:
        try:
            if s.get("t") in ("industrial", "boiler", "traffic"):
                out.append({"n": str(s.get("n", "Source"))[:80], "t": s["t"],
                            "lat": float(s["lat"]), "lon": float(s["lon"])})
        except (KeyError, TypeError, ValueError):
            continue
    return out


@app.post("/api/analyze")
async def analyze_post(r: Req):
    return await run_analysis(r.lat, r.lon, r.pol, r.sources)


@app.get("/api/analyze")
async def analyze(lat: float, lon: float, pol: str = "NO2"):
    return await run_analysis(lat, lon, pol, None)


async def run_analysis(lat, lon, pol, given):
    pol = pol if pol in W else "NO2"
    osm_job = _given(clean_sources(given)) if given else osm_sources
    async with httpx.AsyncClient(timeout=30, headers={"User-Agent": "pollution-tracker/1.0"}) as c:
        wx, aq, osm, fr, sat = await asyncio.gather(
            weather(c, lat, lon), airq(c, lat, lon),
            osm_job if given else osm_sources(c, lat, lon),
            firms(c, lat, lon), s5p(c, lat, lon),
            return_exceptions=True)
    if isinstance(wx, Exception):
        return JSONResponse({"error": "Wind data unavailable"}, status_code=502)
    status = {
        "osm": "error" if isinstance(osm, Exception) else "ok",
        "osm_error": str(osm)[:150] if isinstance(osm, Exception) else "",
        "firms": "off" if fr is None else "error" if isinstance(fr, Exception) else "ok",
        "s5p": "off" if sat is None else "error" if isinstance(sat, Exception) else "ok"}
    srcs = [] + ([] if isinstance(osm, Exception) else osm) + ([] if fr is None or isinstance(fr, Exception) else fr)
    res = []
    for s in srcs:
        v, d = score(s, lat, lon, wx["wd"], wx["ws"], pol)
        res.append({**s, "v": v, "d": round(d, 2)})
    tot = sum(r["v"] for r in res) or 1
    for r in res:
        r["p"] = round(r["v"] / tot * 100, 1)
    res.sort(key=lambda r: -r["p"])
    return {"wind": wx, "air": None if isinstance(aq, Exception) else aq,
            "sat": None if sat is None or isinstance(sat, Exception) else sat,
            "status": status, "sources": res[:40], "count": len(res)}


@app.get("/")
async def index():
    return FileResponse(os.path.join(HERE, "index.html"))
