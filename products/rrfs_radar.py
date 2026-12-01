"""RRFS (deterministic control, 3 km CONUS) composite reflectivity for 11 AM, 2 PM, 5 PM and
8 PM local, from the latest RRFS run covering all four times -- the same map, colors and
layout as the HRRR slide (hrrr_radar.py). RRFS went operational 3 Nov 2026 (SCN 26-48);
hourly cycles run to 18 h, 00/06/12/18Z to 84 h. REFC is pulled from the 2dfld file by
byte range using its .idx."""
import datetime as dt
import tempfile

import numpy as np

from . import hrrr_radar as H
from .common import get, now_utc

OUT_IMG = "rrfs_cref.png"
BASE = "https://nomads.ncep.noaa.gov/pub/data/nccf/com/rrfs/prod"
FILE = "rrfs.{ymd}/{cc:02d}/rrfs.t{cc:02d}z.2dfld.3km.f{ff:03d}.conus.grib2"
SUBSET = (-84.5, -76.5, 24.0, 31.5)  # lon0, lon1, lat0, lat1 kept from the CONUS grid


def _url(init, ff):
    return f"{BASE}/" + FILE.format(ymd=f"{init:%Y%m%d}", cc=init.hour, ff=ff)


def pick_run(now=None):
    """Latest RRFS run on NOMADS (<= the 11 AM valid time) whose forecast reaches 8 PM."""
    now = now or now_utc()
    day = now.astimezone(H.ET).date()
    valids = [dt.datetime(day.year, day.month, day.day, h, tzinfo=H.ET).astimezone(dt.timezone.utc)
              for h in H.HOURS]
    t = min(now, valids[0]).replace(minute=0, second=0, microsecond=0)
    for _ in range(14):
        fmax = 84 if t.hour % 6 == 0 else 18
        fh = [int((v - t).total_seconds() // 3600) for v in valids]
        if fh[-1] <= fmax and H._ok(_url(t, fh[-1]) + ".idx"):
            return t, valids, fh
        t -= dt.timedelta(hours=1)
    raise RuntimeError("no RRFS run found on NOMADS covering 11 AM - 8 PM")


def _refc(init, ff):
    import pygrib
    url = _url(init, ff)
    idx = get(url + ".idx", tries=3, timeout=60).text.splitlines()
    rows = [ln.split(":") for ln in idx if ln.strip()]
    k = next(i for i, r in enumerate(rows) if len(r) > 4 and r[3] == "REFC" and "entire atmosphere" in r[4])
    start = int(rows[k][1])
    end = int(rows[k + 1][1]) - 1 if k + 1 < len(rows) else ""
    import requests
    from .common import UA
    r = requests.get(url, headers={**UA, "Range": f"bytes={start}-{end}"}, timeout=120)
    r.raise_for_status()
    data = r.content
    with tempfile.NamedTemporaryFile(suffix=".grb2") as tf:
        tf.write(data)
        tf.flush()
        g = pygrib.open(tf.name)
        vals, lats, lons = g[1].data()
        g.close()
    lons = np.where(lons > 180, lons - 360, lons)
    m = (lons >= SUBSET[0]) & (lons <= SUBSET[1]) & (lats >= SUBSET[2]) & (lats <= SUBSET[3])
    ii, jj = np.nonzero(m)
    sl = (slice(ii.min(), ii.max() + 1), slice(jj.min(), jj.max() + 1))
    return np.ma.filled(vals, -10)[sl], lats[sl], lons[sl]


def build(out):
    init, valids, fh = pick_run()
    panels = []
    for f in fh:
        vals, lats, lons = _refc(init, f)
        panels.append(H.render_panel(vals, lats, lons))
    H.compose(panels, init, valids, fh, out, model="RRFS", out_name=OUT_IMG,
              source="NOAA/NCEP RRFS control, 3 km (nomads.ncep.noaa.gov)")
    return f"RRFS {init:%d/%HZ} run, F{'/'.join(f'{f:02d}' for f in fh)}"


def probe(out):
    """Debug: list what NOMADS has under the RRFS directories."""
    lines = []
    for u in (BASE + "/", "https://nomads.ncep.noaa.gov/pub/data/nccf/com/rrfs/",
              "https://nomads.ncep.noaa.gov/pub/data/nccf/com/rrfs/v1.0/"):
        try:
            lines.append(f"{u}: " + " ".join(sorted(set(__import__('re').findall(r'href="([^"?/][^"]*)"', get(u, tries=1).text)))[:1500]))
        except Exception as e:  # noqa: BLE001
            lines.append(f"{u}: FAILED {e}")
    try:
        t = pick_run()
        lines.append(f"pick_run: {t}")
    except Exception as e:  # noqa: BLE001
        lines.append(f"pick_run FAILED {e}")
    (out / "rrfs_probe.txt").write_text("\n".join(lines))
    try:
        lines.append(build(out))
    except Exception as e:  # noqa: BLE001
        import traceback
        lines.append(traceback.format_exc())
    (out / "rrfs_probe.txt").write_text("\n".join(lines))
    return "\n".join(lines)
