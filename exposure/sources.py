"""Data readers for KSC 39B Exposure: NBM text bulletins, past NBM runs, SPC outlooks and the
KSC Spaceport Weather Archive (towers, rain gauges, cloud-to-ground lightning).

All times are hours since 1970-01-01 00Z (UTC), called "eh" (epoch hours) below."""
import csv
import datetime as dt
import gzip
import io
import math
import os
import re
import time

import requests

from products.common import UA, _ca_bundle, get, now_utc

PAD = (28.6272, -80.6209)
STATIONS = ("KTTS", "KXMR")          # Shuttle Landing Facility, Cape Canaveral Skid Strip
UTC = dt.timezone.utc
S3 = "https://noaa-nbm-grib2-pds.s3.amazonaws.com"
KSC = "https://kscweather.ksc.nasa.gov"


DEADLINE = [None]                    # time.monotonic() after which the slower archives are given up


def check(name):
    """Testing aid: fail like an unreachable site when the workflow is told to pretend one is down."""
    if name in os.environ.get("PRETEND_DOWN", "").replace(",", " ").split():
        raise requests.ConnectionError(f"{name} is down (test)")


def left(t):
    """Seconds to allow for a request: at most t, and never past the deadline."""
    if DEADLINE[0] is None:
        return t
    r = DEADLINE[0] - time.monotonic()
    if r < 3:
        raise TimeoutError("ran out of time")
    return min(t, r)


def eh(t):
    return t.timestamp() / 3600


def from_eh(h):
    return dt.datetime.fromtimestamp(h * 3600, UTC)


# ---------------------------------------------------------------- NBM bulletins
def _station_blocks(url, stations):
    """Stream a bulk bulletin file (tens of MB) and keep only the wanted stations."""
    want, out, cur = set(stations), {}, None
    with requests.get(url, headers=UA, timeout=60, stream=True) as r:
        r.raise_for_status()
        for raw in r.iter_lines():
            line = raw.decode("ascii", "replace")
            if "GUIDANCE" in line:
                name = line.split()[0]
                if name in want and name not in out:
                    cur = out[name] = []
                else:
                    cur = None
                    if len(out) == len(want):
                        break
            if cur is not None:
                cur.append(line.rstrip())
    missing = want - set(out)
    if missing:
        raise RuntimeError(f"{', '.join(sorted(missing))} not in {url}")
    return out


def parse_bulletin(lines, cycle):
    """Fixed-width bulletin -> {element: {valid eh: value}}. Columns are aligned on the ends of
    the FHR (or, for NBH, UTC) numbers."""
    head = re.search(r"GUIDANCE\s+(\d+)/(\d+)/(\d+)\s+(\d\d)00 UTC", lines[0])
    if not head:
        raise RuntimeError(f"unexpected bulletin header: {lines[0]!r}")
    mo, dd, yy, hh = map(int, head.groups())
    if dt.datetime(yy, mo, dd, hh, tzinfo=UTC) != cycle:
        raise RuntimeError(f"bulletin is for {head.group(0)}, wanted {cycle:%Y-%m-%d %HZ}")
    rows = {ln[:6].split()[0]: ln for ln in lines[1:] if ln[:6].split()}
    c0 = eh(cycle)
    if "FHR" in rows:
        cols = [(m.end(), c0 + int(m.group())) for m in re.finditer(r"\d+", rows["FHR"])]
    else:
        ends = [m.end() for m in re.finditer(r"\d+", rows["UTC"])]
        cols = [(e, c0 + i + 1) for i, e in enumerate(ends)]
    out = {}
    for k, ln in rows.items():
        if k in ("UTC", "FHR", "DT"):
            continue
        ln = ln.ljust(cols[-1][0])
        d = {}
        for e, t in cols:
            s = ln[e - 3:e].replace("|", " ").strip()
            if re.fullmatch(r"-?\d+", s):
                d[t] = int(s)
        out[k] = d
    return out


def fill_start(nbm, cycle):
    """NBS bulletins of the hourly runs begin about 6 h after the run. Fill the hours before that: temperature and
    wind from the same run's hourly bulletin, rain and lightning chances from the last main run."""
    main = cycle - dt.timedelta(hours=(cycle.hour - 1) % 6)
    if main > cycle:
        main -= dt.timedelta(hours=6)
    old = _station_blocks(f"{S3}/blend.{main:%Y%m%d}/{main:%H}/text/blend_nbstx.t{main:%H}z", STATIONS)
    for st in STATIONS:
        new, hourly, prev = nbm["nbs"][st], nbm["nbh"][st], parse_bulletin(old[st], main)
        first = min(new["TMP"])
        for k in ("TMP", "WSP", "GST", "WDR"):
            add = {t: v for t, v in hourly[k].items() if t < first}
            if first - eh(cycle) > 1 and not add:
                raise RuntimeError(f"no hourly {k}")
            new[k] = add | new[k]
        for k in ("P06", "T06", "T03"):
            t0 = min(new.get(k, {}), default=math.inf)
            new[k] = {t: v for t, v in prev.get(k, {}).items() if t < t0} | new.get(k, {})
        print(st, "start filled from the hourly bulletin:", len(add), "hours; chances from", main)


def nbm_latest():
    """Newest cycle that has all four bulletins. -> (cycle, {product: {station: parsed}})
    Normally only the four main cycles are used. NBM_HOURS=any also allows the hourly ones in between (for an
    extra forecast at a chosen time); NBM_HOURS=6 allows only 06Z (testing)."""
    hours = os.environ.get("NBM_HOURS", "").strip()
    hours = set(range(24)) if hours == "any" else {int(hours)} if hours.isdigit() else {1, 7, 13, 19}
    now = now_utc().replace(minute=0, second=0, microsecond=0)
    check("nbm")
    prods = ("nbh", "nbs", "nbe", "nbx")
    errors = []
    for back in range(1, 19 if len(hours) > 1 else 25):
        c = now - dt.timedelta(hours=back)
        if c.hour not in hours:
            continue
        base = f"{S3}/blend.{c:%Y%m%d}/{c:%H}/text/blend_{{}}tx.t{c:%H}z"
        try:
            if any(requests.head(base.format(p), headers=UA, timeout=30).status_code != 200 for p in prods):
                errors.append(f"{c:%d/%HZ} incomplete")
                continue
            out = {p: {s: parse_bulletin(b, c) for s, b in _station_blocks(base.format(p), STATIONS).items()}
                   for p in prods}
            if c.hour % 6 != 1:
                fill_start(out, c)
            return c, out
        except Exception as e:  # noqa: BLE001
            errors.append(f"{c:%d/%HZ}: {e}")
    raise RuntimeError("no complete NBM cycle in the last 18 h (" + "; ".join(errors) + ")")


def nbm_archive(days):
    """Past NBS runs (06Z only) from the Iowa State archive.
    -> {run eh: {station: {valid eh: {field: value}}}}"""
    check("iem")
    end = now_utc()
    a = end - dt.timedelta(days=days)
    out = {}
    for i, st in enumerate(STATIONS):
        if i:
            time.sleep(left(30))        # the archive rate-limits
        url = ("https://mesonet.agron.iastate.edu/cgi-bin/request/mos.py?station=" + st +
               f"&model=NBS&sts={a:%Y-%m-%d}T00:00Z&ets={end:%Y-%m-%dT%H}:00Z&format=csv")
        for k in range(4):
            try:
                r = requests.get(url, headers=UA, timeout=left(90))
                if r.status_code == 200:
                    break
            except requests.RequestException as e:
                print(st, "archive:", e)
                if k == 3:
                    raise
            time.sleep(left(45 * (k + 1)))
        r.raise_for_status()
        for row in csv.DictReader(io.StringIO(r.text)):
            run = dt.datetime.fromisoformat(row["runtime"]).replace(tzinfo=UTC)
            if run.hour != 6:
                continue
            v = dt.datetime.fromisoformat(row["ftime"]).replace(tzinfo=UTC)

            def f(k):
                try:
                    return float(row.get(k) or "nan")
                except ValueError:
                    return math.nan
            out.setdefault(eh(run), {}).setdefault(st, {})[eh(v)] = {
                "TMP": f("tmp"), "WSP": f("wsp"), "GST": f("gst"), "WDR": f("wdr"), "P06": f("p06"), "TXN": f("txn"),
                "T06": f("t06_2"), "T03": f("t03")}
    return {r: d for r, d in out.items() if len(d) == 2}


# ---------------------------------------------------------------- KSC archive
class KscArchive:
    def __init__(self):
        check("ksc")
        self.s = requests.Session()
        self.s.verify = _ca_bundle("kscweather.ksc.nasa.gov")
        self.s.headers.update(UA)

    def search(self, page, start, end, sites=()):
        url = f"{KSC}/wxarchive/{page}"
        last = None
        for k in range(3):
            try:
                html = self.s.get(url, timeout=left(45))
                html.raise_for_status()
                form = re.search(rf'<form[^>]*action="[^"]*{page}/Search"[^>]*>(.*?)</form>', html.text, re.S | re.I)
                if not form:
                    raise RuntimeError(f"{page} search form not found")
                data = []
                for tag in re.findall(r"<input\b[^>]*>", form.group(1), re.I):
                    n = re.search(r'\bname="([^"]+)"', tag)
                    ty = (re.search(r'\btype="([^"]+)"', tag) or [0, "text"])[1].lower()
                    if not n or ty in ("submit", "button", "radio", "checkbox") or \
                            n.group(1) in ("startDate", "startTime", "endDate", "endTime"):
                        continue
                    v = re.search(r'\bvalue="([^"]*)"', tag)
                    data.append((n.group(1), v.group(1) if v else ""))
                data += [("startDate", f"{start:%m/%d/%Y}"), ("startTime", f"{start:%H:%M:%S}"),
                         ("endDate", f"{end:%m/%d/%Y}"), ("endTime", f"{end:%H:%M:%S}")]
                data += [("sites", s) for s in sites]
                r = self.s.post(url + "/Search", data=data, timeout=left(120))
                r.raise_for_status()
                ex = re.search(rf'/wxarchive/{page}/Export/[^"\'\s<>]+', r.text)
                if not ex:
                    if re.search(r"no (records|results|data)", r.text, re.I):
                        return []
                    raise RuntimeError(f"{page}: no export link")
                x = self.s.get(KSC + ex.group(0), timeout=left(120))
                x.raise_for_status()
                time.sleep(1.5)
                return list(csv.reader(io.StringIO(x.text)))[1:]
            except TimeoutError:
                raise last or TimeoutError(f"{page}: ran out of time")
            except Exception as e:  # noqa: BLE001
                last = e
                time.sleep(5 * (k + 1))
        raise last


def _stamp(d, t):
    m, dd, y = map(int, d.split("/"))
    h, mi = map(int, t.split(":")[:2])
    return eh(dt.datetime(y, m, dd, h, mi, tzinfo=UTC))


def _num(x):
    try:
        return float(x)
    except ValueError:
        return None


def _chunks(start, end, days):
    a = start
    while a < end:
        b = min(a + dt.timedelta(days=days), end)
        yield a, b
        a = b


TOWER_COLS = ["t", "T1", "T2", "s1", "p1", "d1", "s2", "p2", "d2", "T54", "T204"]


def towers(days, cache_path=None):
    """5-minute records {eh: {col: value}}. 1 = LC39 B NE, 2 = LC39 B SW (both 132 ft);
    T54/T204 = Tower 0313 about 2 miles inland. Cached so that only new data are requested."""
    rec = {}
    if cache_path and cache_path.exists():
        with gzip.open(cache_path, "rt") as f:
            for row in csv.DictReader(f):
                rec[round(float(row["t"]), 3)] = {k: float(v) for k, v in row.items() if k != "t" and v != ""}
    end = now_utc()
    first = end - dt.timedelta(days=days)
    keep = eh(first)
    rec = {t: v for t, v in rec.items() if t >= keep}
    start = from_eh(max(rec) - 6) if rec and min(rec) < keep + 48 else first
    rows, cached = [], len(rec)
    try:
        ka = KscArchive()
        for a, b in _chunks(start, end, 6):
            rows += ka.search("WeatherTower", a, b, ("913", "915", "866"))
    except Exception as e:  # noqa: BLE001
        if cached < 5000:
            raise
        print("tower archive:", e, "- using saved tower data")      # enough to fit the corrections
    for c in rows:
        site, h = c[2].strip(), c[3].strip()
        t = round(_stamp(c[0], c[1]), 3)
        T, s, p, d = _num(c[11]), _num(c[5]), _num(c[7]), _num(c[4])
        ok = T is not None and 25 < T < 100
        o = rec.setdefault(t, {})
        if site.startswith("LC39 B") and h == "132":
            n = "1" if site.endswith("NE") else "2"
            if ok:
                o["T" + n] = T
            if s is not None and p is not None and s <= p < 100 and p <= 3 * s + 12:
                o["s" + n], o["p" + n], o["d" + n] = s, p, d or 0.0
        elif site.startswith("0313") and ok and h in ("54", "204"):
            o["T" + h] = T
    if cache_path:
        with gzip.open(cache_path, "wt", newline="") as f:
            w = csv.writer(f)
            w.writerow(TOWER_COLS)
            for t in sorted(rec):
                w.writerow([t] + [rec[t].get(k, "") for k in TOWER_COLS[1:]])
    return rec


def rain_tips(days):
    """[(eh, inches)] at gauges RG08 and RG09, both within a mile of the pad."""
    end = now_utc()
    ka, out = KscArchive(), []
    for a, b in _chunks(end - dt.timedelta(days=days), end, 6):
        for c in ka.search("Rainfall", a, b, ("8", "9")):
            v = _num(c[3])
            if v:
                out.append((_stamp(c[0], c[1]), v))
    return out


def cg_strikes(days, radius_nm=20):
    """[eh] of cloud-to-ground strikes within radius_nm of the pad."""
    end = now_utc()
    ka, out = KscArchive(), []
    for a, b in _chunks(end - dt.timedelta(days=days), end, 30):
        for c in ka.search("MerlinCloudToGround", a, b):
            la, lo = _num(c[2]), _num(c[3])
            if la is None or lo is None:
                continue
            if math.hypot((la - PAD[0]) * 60, (lo - PAD[1]) * 60 * math.cos(math.radians(PAD[0]))) <= radius_nm:
                out.append(_stamp(c[0], c[1]))
    return out


# ---------------------------------------------------------------- SPC
def _in_ring(r, x, y):
    c, j = False, len(r) - 1
    for i in range(len(r)):
        (a, b), (d, e) = r[i][:2], r[j][:2]
        if (b > y) != (e > y) and x < (d - a) * (y - b) / (e - b) + a:
            c = not c
        j = i
    return c


def _labels_at_pad(g):
    y, x = PAD
    out, span = [], None
    for f in g["features"]:
        p, geo = f["properties"], f.get("geometry") or {}
        ts = [eh(dt.datetime.strptime(str(p[k]), "%Y%m%d%H%M").replace(tzinfo=UTC)) for k in ("VALID", "EXPIRE")]
        span = ts
        polys = {"Polygon": [geo.get("coordinates")], "MultiPolygon": geo.get("coordinates")}.get(geo.get("type"), [])
        if any(q and _in_ring(q[0], x, y) and not any(_in_ring(h, x, y) for h in q[1:]) for q in polys):
            out.append(p["LABEL"])
    return out, span


def spc():
    """-> [{start, end, day, cat, hail, text}] with hail already worded for the table."""
    base = "https://www.spc.noaa.gov/products/"
    now, days, notes = eh(now_utc()), [], []

    def gj(name):
        check("spc")
        g = get(f"{base}{name}.nolyr.geojson").json()
        return _labels_at_pad(g)

    def prob(labels):
        v = [float(x) for x in labels if re.fullmatch(r"0?\.\d+", x)]
        return max(v) if v else 0.0
    for d in (1, 2, 3):
        try:
            cat, span = gj(f"outlook/day{d}otlk_cat")
            if not span or span[1] < now:
                raise RuntimeError("outlook out of date")
            h, _ = gj(f"outlook/day{d}otlk_" + ("hail" if d < 3 else "prob"))
            p = prob(h)
            word = "0%" if not p else (f"{p:.0%}" if d < 3 else f"≤{p:.0%}")
            sev = [c for c in cat if c in ("MRGL", "SLGT", "ENH", "MDT", "HIGH")]
            days.append({"day": d, "start": span[0], "end": span[1], "severe": sev[-1] if sev else "", "hail": word})
        except Exception as e:  # noqa: BLE001
            notes.append(f"SPC Day {d}: {e}")
    try:
        check("spc")
        txt = get("https://tgftp.nws.noaa.gov/data/raw/ac/acus48.kwns.swo.d48.txt").text
        m = re.search(r"Valid (\d\d)(\d\d)00Z - (\d\d)(\d\d)00Z", txt)
        iss = re.search(r"ACUS48 KWNS (\d\d)(\d\d)(\d\d)", txt)
        ref = now_utc()
        t0 = next(ref.date() + dt.timedelta(days=k) for k in range(-2, 9)
                  if (ref.date() + dt.timedelta(days=k)).day == int(m.group(1)))
        start = eh(dt.datetime(t0.year, t0.month, t0.day, 12, tzinfo=UTC))
        age = (ref.day - int(iss.group(1))) % 28
        if age > 1:
            raise RuntimeError("text outlook out of date")
        low = re.search(r"(potential|threat|risk)[^.]*\b(low|limited|minimal|negligible|unlikely)|limit the\s+potential|"
                        r"dry and stable|unlikely|too low", txt, re.I)
        if re.search(r"\d\d\s?%|percent|delineat|area (has|have) been", txt, re.I):
            low = None                  # an area is drawn somewhere: trust only the polygons below
        for i in range(5):
            a = start + 24 * i
            word, sev = ("Near 0" if low else "See SPC"), ""
            try:
                lab, span = gj(f"exper/day4-8/day{i + 4}prob")
                if span and abs(span[0] - a) < 1:
                    p = prob(lab)
                    word, sev = (f"≤{p:.0%}", "D4-8") if p else ("Near 0", "")
            except Exception:  # noqa: BLE001
                pass
            days.append({"day": i + 4, "start": a, "end": a + 24, "severe": sev, "hail": word})
    except Exception as e:  # noqa: BLE001
        notes.append(f"SPC Day 4-8: {e}")
    return days, notes
