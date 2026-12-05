"""KXMR time-height meteograms for the model-comparison page (GFS, ECMWF, UKMET, NAM), drawn
with the deck's renderer (assets/meteogram.js), each with its 10-m wind speed/gust panel.
GFS/ECMWF/UKMET profiles come from Open-Meteo; the NAM profile from the NAM 12 km BUFKIT file
for KXMR on the Iowa State archive, interpolated to the same pressure levels."""
import base64
import datetime as dt
import io
import json
import math

from PIL import Image

from .browser_products import all_launches
from .common import ASSETS, get, now_utc

LEVELS = [1000, 975, 950, 925, 900, 850, 800, 750, 700, 650, 600, 550, 500, 450, 400, 350, 300, 250, 200, 150]
BUFKIT = "https://mtarchive.geol.iastate.edu/{t:%Y/%m/%d}/bufkit/{t:%H}/nam/nam_kxmr.buf"


def _rh(t, td):
    es = lambda x: 6.112 * math.exp(17.67 * x / (x + 243.5))  # noqa: E731
    return max(0.0, min(100.0, 100 * es(td) / es(t)))


def parse_bufkit(text):
    """-> (lat, lon, [(valid datetime, [(pres, tmpc, dwpc, drct, sknt, hght), ...]), ...])"""
    lines = text.splitlines()
    params = None
    lat = lon = None
    out, i = [], 0
    while i < len(lines):
        ln = lines[i].strip()
        if ln.startswith("SNPARM") and params is None:
            params = [p.strip() for p in ln.split("=", 1)[1].split(";")]
        if ln.startswith("STID") and "TIME" in ln and params:
            tm = ln.split("TIME =")[1].strip()
            valid = dt.datetime.strptime(tm, "%y%m%d/%H%M").replace(tzinfo=dt.timezone.utc)
            j = i + 1
            while j < len(lines) and not lines[j].strip().startswith("PRES"):
                if lines[j].strip().startswith("SLAT") and lat is None:
                    parts = lines[j].split()
                    lat, lon = float(parts[2]), float(parts[5])
                j += 1
            j += 1
            while j < len(lines) and not lines[j].strip()[:1].isdigit() and not lines[j].strip().startswith("-"):
                j += 1  # rest of the column-name header
            vals = []
            while j < len(lines) and lines[j].strip() and not lines[j].strip().startswith("STID"):
                vals += [float(v) for v in lines[j].split()]
                j += 1
            n = len(params)
            rows = [vals[k:k + n] for k in range(0, len(vals) - n + 1, n)]
            P = {p: params.index(p) for p in ("PRES", "TMPC", "DWPC", "DRCT", "SKNT", "HGHT")}
            out.append((valid, [(r[P["PRES"]], r[P["TMPC"]], r[P["DWPC"]], r[P["DRCT"]], r[P["SKNT"]], r[P["HGHT"]]) for r in rows]))
            i = j
            continue
        if ln.startswith("STN") and "YYMMDD/HHMM" in ln:
            break  # surface section
        i += 1
    return lat, lon, out


def _interp(prof, p, k):
    """value of column k at pressure p (log-p interpolation); None outside the profile"""
    for a in range(len(prof) - 1):
        p0, p1 = prof[a][0], prof[a + 1][0]
        if p0 >= p >= p1:
            f = (math.log(p0) - math.log(p)) / (math.log(p0) - math.log(p1)) if p0 != p1 else 0
            v0, v1 = prof[a][k], prof[a + 1][k]
            if v0 < -9000 or v1 < -9000:
                return None
            return v0 + (v1 - v0) * f
    return None


def nam_data():
    """Latest NAM BUFKIT run for KXMR -> (Open-Meteo-shaped data, run time)."""
    t = now_utc().replace(minute=0, second=0, microsecond=0)
    t = t.replace(hour=t.hour - t.hour % 6)
    for _ in range(4):
        try:
            text = get(BUFKIT.format(t=t), tries=2, timeout=60).text
            lat, lon, snd = parse_bufkit(text)
            if len(snd) > 20:
                break
        except Exception:  # noqa: BLE001
            pass
        t -= dt.timedelta(hours=6)
    else:
        raise RuntimeError("no NAM BUFKIT file for KXMR in the last 24 h")
    H = {"time": [f"{v:%Y-%m-%dT%H:%M}" for v, _ in snd]}
    for p in LEVELS:
        for key in ("temperature", "relative_humidity", "wind_speed", "wind_direction", "geopotential_height"):
            H[f"{key}_{p}hPa"] = []
        for _, prof in snd:
            tc, td = _interp(prof, p, 1), _interp(prof, p, 2)
            # wind: interpolate u/v, not direction
            def uv(r):
                d, s = math.radians(r[3]), r[4]
                return -s * math.sin(d), -s * math.cos(d)
            u = v = None
            for a in range(len(prof) - 1):
                p0, p1 = prof[a][0], prof[a + 1][0]
                if p0 >= p >= p1:
                    f = (math.log(p0) - math.log(p)) / (math.log(p0) - math.log(p1)) if p0 != p1 else 0
                    (u0, v0), (u1, v1) = uv(prof[a]), uv(prof[a + 1])
                    u, v = u0 + (u1 - u0) * f, v0 + (v1 - v0) * f
                    break
            H[f"temperature_{p}hPa"].append(tc)
            H[f"relative_humidity_{p}hPa"].append(_rh(tc, td) if tc is not None and td is not None else None)
            H[f"wind_speed_{p}hPa"].append(math.hypot(u, v) if u is not None else None)
            H[f"wind_direction_{p}hPa"].append((math.degrees(math.atan2(-u, -v)) % 360) if u is not None else None)
            H[f"geopotential_height_{p}hPa"].append(_interp(prof, p, 5))
    return {"latitude": lat or 28.47, "longitude": lon or -80.55, "hourly": H}, t


def build(out, browser):
    js = (ASSETS / "meteogram.js").read_text()
    launches, _ = all_launches(browser, out)
    notes, meta = [], {}
    jobs = [("gfs", {}), ("ecmwf", {}), ("ukmet", {})]
    try:
        nd, nrun = nam_data()
        jobs.append(("nam", {"data": nd, "run": nrun.isoformat(), "days": 3.5}))
    except Exception as e:  # noqa: BLE001
        notes.append(f"NAM failed ({e})")
    for model, extra in jobs:
        page = browser.new_page()
        page.set_default_timeout(400000)
        try:
            page.set_content("<html><body></body></html>")
            page.add_script_tag(content=js)
            res = page.evaluate(
                """async (o) => { const r = await buildMeteogram(Object.assign({W: 1600, H: 889}, o));
                                  return [r.canvas.toDataURL('image/png'), r.run ? r.run.toISOString() : null]; }""",
                dict({"model": model, "launches": launches}, **extra))
            png = base64.b64decode(res[0].split(",", 1)[1])
            Image.open(io.BytesIO(png)).convert("RGB").save(out / f"kxmr_{model}.png", optimize=True)
            meta[model] = res[1]
            notes.append(f"{model} {res[1]}")
        except Exception as e:  # noqa: BLE001
            notes.append(f"{model} failed ({str(e)[:200]})")
        finally:
            page.close()
    meta["built"] = now_utc().isoformat()
    (out / "kxmr_meteograms.json").write_text(json.dumps(meta, indent=1))
    return "; ".join(notes)



def probe(out, browser=None):
    import re
    t = now_utc()
    lines = []
    for u in (f"https://mtarchive.geol.iastate.edu/thredds/catalog/mtarchive/{t:%Y/%m/%d}/bufkit/catalog.html",
              f"https://mtarchive.geol.iastate.edu/thredds/catalog/mtarchive/{t:%Y/%m/%d}/bufkit/06/nam/catalog.html",
              "https://mtarchive.geol.iastate.edu/2026/11/02/bufkit/12/nam/nam_kxmr.buf",
              f"https://mtarchive.geol.iastate.edu/{t:%Y/%m/%d}/bufkit/06/nam/nam_kxmr.buf",
              "https://mesonet.agron.iastate.edu/api/1/nws/bufkit.json?station=KXMR&model=NAM",
              "https://www.meteo.psu.edu/bufkit/data/NAM/nam_kxmr.buf",
              "https://www.meteo.psu.edu/bufkit/data/NAM/latest/nam_kxmr.buf"):
        try:
            txt = get(u, tries=1, timeout=40).text
            lines.append(f"{u}: OK {len(txt)} chars | " + re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", txt[:700])))
        except Exception as e:  # noqa: BLE001
            lines.append(f"{u}: FAILED {e}")
    (out / "probe.txt").write_text("\n".join(lines))
    return "\n".join(lines)
