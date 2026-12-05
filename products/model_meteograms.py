"""KXMR time-height meteograms for the model-comparison page (GFS, ECMWF, UKMET, RRFS), drawn
with the deck's renderer (assets/meteogram.js), each with its 10-m wind speed/gust panel.
GFS/ECMWF/UKMET come from Open-Meteo. RRFS (which replaced the NAM in Nov 2026; NAM BUFKIT
files are no longer produced) comes from the RRFS BUFKIT file for XMR on the Iowa State
archive: its profile interpolated to the same pressure levels, its 10-m wind from the
BUFKIT surface section (which carries no gust)."""
import base64
import datetime as dt
import io
import json
import math

from PIL import Image

from .browser_products import all_launches
from .common import ASSETS, get, now_utc

LEVELS = [1000, 975, 950, 925, 900, 850, 800, 750, 700, 650, 600, 550, 500, 450, 400, 350, 300, 250, 200, 150]
BUFKIT = "https://mtarchive.geol.iastate.edu/{t:%Y/%m/%d}/bufkit/{t:%H}/rrfs/rrfs_xmr.buf"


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
            while j < len(lines) and lines[j].strip() and not lines[j].strip()[0].isalpha():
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
    # surface section: header names over several lines, then records of that many values
    sfc = {}
    if i < len(lines):
        names, j = [], i
        while j < len(lines) and not (lines[j].split() and lines[j].split()[0].isdigit()):
            names += lines[j].split()
            j += 1
        vals = " ".join(lines[j:]).split()
        n = len(names)
        for k in range(0, len(vals) - n + 1, n):
            rec = dict(zip(names, vals[k:k + n]))
            try:
                tv = dt.datetime.strptime(rec["YYMMDD/HHMM"], "%y%m%d/%H%M").replace(tzinfo=dt.timezone.utc)
                u, v = float(rec["UWND"]), float(rec["VWND"])
                if u > -9000 and v > -9000:
                    sfc[tv] = math.hypot(u, v) * 1.943844  # m/s -> kt
            except (KeyError, ValueError):
                pass
    return lat, lon, out, sfc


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


def rrfs_data():
    """Latest 84-h (00/06/12/18Z) RRFS BUFKIT run for XMR -> (Open-Meteo-shaped data, run time)."""
    t = now_utc().replace(minute=0, second=0, microsecond=0)
    t = t.replace(hour=t.hour - t.hour % 6)
    for _ in range(4):
        try:
            text = get(BUFKIT.format(t=t), tries=2, timeout=60).text
            lat, lon, snd, sfc = parse_bufkit(text)
            if len(snd) > 20:
                break
        except Exception:  # noqa: BLE001
            pass
        t -= dt.timedelta(hours=6)
    else:
        raise RuntimeError("no RRFS BUFKIT file for XMR in the last 24 h")
    H = {"time": [f"{v:%Y-%m-%dT%H:%M}" for v, _ in snd]}
    H["wind_speed_10m"] = [sfc.get(v) for v, _ in snd]
    H["wind_gusts_10m"] = [None for _ in snd]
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
        rd, rrun = rrfs_data()
        jobs.append(("rrfs", {"data": rd, "run": rrun.isoformat(), "days": 3.5}))
    except Exception as e:  # noqa: BLE001
        notes.append(f"RRFS failed ({e})")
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






def live_preview(out, browser):
    """Preview: the live dashboard's renderer from its wind-panel branch, every model."""
    js = get("https://raw.githubusercontent.com/Astromet/ksc-meteograms/wind-panel/meteogram.js", tries=2).text
    notes = []
    for m in ("gfs", "ecmwf", "ukmo", "icon", "gem", "rrfs", "hrrr"):
        page = browser.new_page()
        page.set_default_timeout(400000)
        try:
            page.set_content("<html><body></body></html>")
            page.add_script_tag(content=js)
            res = page.evaluate("""async (m) => { const r = await buildMeteogram({model: m, W: 1600, H: 889});
                                   return r.canvas.toDataURL('image/png'); }""", m)
            Image.open(io.BytesIO(base64.b64decode(res.split(",", 1)[1]))).convert("RGB").save(out / f"live_{m}.png", optimize=True)
            notes.append(m)
        except Exception as e:  # noqa: BLE001
            notes.append(f"{m} failed ({str(e)[:160]})")
        finally:
            page.close()
    return "; ".join(notes)


def live_check(out, browser=None):
    t = get("https://astromet.github.io/ksc-meteograms/meteogram.js?x=" + str(int(now_utc().timestamp())), tries=2).text
    h = get("https://astromet.github.io/ksc-meteograms/?x=" + str(int(now_utc().timestamp())), tries=2).text
    r = f"sfcPanel in live js: {'sfcPanel' in t}; page loads v=20261205a: {'20261205a' in h}"
    (out / "check.txt").write_text(r)
    return r
