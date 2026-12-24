"""Bias correction, verification and block values for KSC 39B Exposure."""
import datetime as dt
import math
from zoneinfo import ZoneInfo

import numpy as np
from scipy.interpolate import PchipInterpolator
from scipy.stats import norm

from .sources import eh, from_eh

ET = ZoneInfo("America/New_York")
DIRS = "N NNE NE ENE E ESE SE SSE S SSW SW WSW W WNW NW NNW".split()
HL = {"all days equal": 0, "30-day half-life": 30, "14-day half-life": 14, "7-day half-life": 7}
STN = {"average": (0.5, 0.5), "KTTS": (1, 0), "KXMR": (0, 1)}

# Fitted Nov 9 - Dec 22, 2026. Used only when the tower or past-NBM history cannot be read.
FALLBACK = {
    6: {"T": {(0, 0): (.87, 3.03), (0, 1): (.46, 1.84), (1, 0): (1.25, -1.13), (1, 1): (1.10, -1.41),
              (2, 0): (-.10, -1.31), (2, 1): (.17, -.56), (3, 0): (.98, 1.76), (3, 1): (1.01, 1.57)},
        "s": (3.31, 1.21, 2.78), "p": (5.05, 1.07, 1.06)},
    3: {"T": {(0, 0): (1.37, 2.86), (0, 1): (.75, 1.73), (1, 0): (1.18, 3.09), (1, 1): (.68, 1.85),
              (2, 0): (1.50, -.11), (2, 1): (.86, -1.03), (3, 0): (-1.18, -1.17), (3, 1): (-1.44, -1.35),
              (4, 0): (-2.42, -1.61), (4, 1): (-2.10, -.73), (5, 0): (.10, -1.02), (5, 1): (.74, -.31),
              (6, 0): (1.35, 1.43), (6, 1): (1.23, 1.42), (7, 0): (1.25, 2.67), (7, 1): (1.02, 2.20)},
        "s": (3.10, 1.19, 2.74), "p": (4.54, 1.04, 1.19)}}
PEAK_SD = {6: 4.6, 3: 4.9}


def blocks(start, end, width):
    """Local-time blocks [(eh start, eh end, local date, index)] covering start..end."""
    out, day = [], from_eh(start).astimezone(ET).date()
    while True:
        for i in range(24 // width):
            a = dt.datetime(day.year, day.month, day.day, i * width, tzinfo=ET)
            nxt = day if (i + 1) * width < 24 else day + dt.timedelta(days=1)
            b = dt.datetime(nxt.year, nxt.month, nxt.day, (i + 1) * width % 24, tzinfo=ET)
            if eh(b) <= start:
                continue
            if eh(a) >= end:
                return out
            out.append((eh(a), eh(b), day, i))
        day += dt.timedelta(days=1)


def is_night(i, width):
    h = i * width
    return int(h < 6 or h >= 18)


# ---------------------------------------------------------------- tower observations
class Obs:
    def __init__(self, rec):
        self.t = np.array(sorted(rec))
        g = lambda k: np.array([rec[t].get(k, np.nan) for t in self.t], float)  # noqa: E731
        T132 = np.nanmean(np.vstack([g("T1"), g("T2")]), axis=0) if len(self.t) else np.array([])
        shape = .52 * (g("T204") - g("T54"))
        hr = np.floor(self.t).astype(int) % 24
        typ = {h: np.nanmean(shape[hr == h]) if np.isfinite(shape[hr == h]).any() else np.nan for h in range(24)}
        mid = np.nanmean([v for v in typ.values()]) if any(np.isfinite(v) for v in typ.values()) else 0.3
        fill = np.array([typ[h] if np.isfinite(typ[h]) else mid for h in hr])
        self.T54 = T132 - np.where(np.isfinite(shape), shape, fill)
        self.T132 = T132
        self.s = np.nanmax(np.vstack([g("s1"), g("s2")]), axis=0)
        self.p = np.nanmax(np.vstack([g("p1"), g("p2")]), axis=0)

    def block(self, a, b, need=0.75):
        m = (self.t >= a - .01) & (self.t <= b + .01)
        T, s, p = (x[m][np.isfinite(x[m])] for x in (self.T54, self.s, self.p))
        n = need * (b - a) * 12
        if min(len(T), len(s), len(p)) < max(n, 1):
            return None
        return float(T.min()), float(T.max()), float(s.max()), float(p.max())


# ---------------------------------------------------------------- NBM as continuous series
class Series:
    """Interpolated NBM for both stations. f[station][field] = {eh: value}."""

    def __init__(self, f, smooth_after=None, maxes=None, alpha=0.0):
        """maxes = {station: {19Z eh: NBM daily high}}. NBM's daily high can differ by several degrees from
        the peak of its own 3-hourly temperatures; alpha (0 to 1) is how far to move toward the daily high."""
        self.h, self.v = {}, {}
        for st in ("KTTS", "KXMR"):
            for k in ("TMP", "WSP", "GST", "WDR"):
                d = {t: x for t, x in f[st].get(k, {}).items() if x == x}
                h = np.array(sorted(d), float)
                self.h[st, k], self.v[st, k] = h, np.array([d[t] for t in h], float)
        x = "KXMR"
        n = min(len(self.h[x, "WSP"]), len(self.h[x, "WDR"]))
        r = np.radians(10 * self.v[x, "WDR"][:n])
        self.u, self.w = self.v[x, "WSP"][:n] * np.sin(r), self.v[x, "WSP"][:n] * np.cos(r)
        self.first = max(self.h[s, "TMP"][0] for s in ("KTTS", "KXMR"))
        self.last = min(self.h[s, "TMP"][-1] for s in ("KTTS", "KXMR"))
        self.smooth_after = None
        self.bumps = {"KTTS": [], "KXMR": []}
        found = {"KTTS": [], "KXMR": []}
        for st in self.bumps:
            for m, v in (maxes or {}).get(st, {}).items():
                day = np.arange(m - 7, m + 5.01, .5)            # 12Z to 00Z
                if v != v or not alpha or day[0] < self.first or day[-1] > (smooth_after or self.last):
                    continue
                y = self.temp(day, st)
                found[st].append((day[y.argmax()], alpha * (v - y.max())))
        self.bumps = found
        self.smooth_after = smooth_after
        self.pch = {}
        if smooth_after:
            for st in ("KTTS", "KXMR"):
                d = dict(zip(self.h[st, "TMP"], self.v[st, "TMP"]))
                d.update({t: v for t, v in (maxes or {}).get(st, {}).items() if t > smooth_after})
                k = sorted(d)
                self.pch[st] = PchipInterpolator(k, [d[t] for t in k])

    def temp(self, a, st):
        y = np.interp(a, self.h[st, "TMP"], self.v[st, "TMP"])
        if self.smooth_after:
            y = np.where(a <= self.smooth_after, y, self.pch[st](np.clip(a, None, self.last)))
        for c, d in self.bumps[st]:
            y = y + d * np.exp(-((a - c) / 3) ** 2)
        return y

    def block(self, a, b, adjust=None):
        """Predictors for one block, or None if the run does not cover it."""
        t = np.arange(a, b + .01, .5)
        t = t[(t >= self.first) & (t <= self.last)]
        if len(t) < 2:
            return None
        T = {s: self.temp(t, s) for s in ("KTTS", "KXMR")}
        if adjust is not None:
            T = {s: v + adjust(t) for s, v in T.items()}
        x = "KXMR"
        W = np.interp(t, self.h[x, "WSP"], self.v[x, "WSP"])
        G = np.interp(t, self.h[x, "GST"], self.v[x, "GST"])
        u, w = np.interp(t, self.h[x, "WSP"], self.u), np.interp(t, self.h[x, "WSP"], self.w)
        ang = lambda p, q: math.degrees(math.atan2(p, q)) % 360  # noqa: E731
        d = ang(u.mean(), w.mean())
        out = {"wind": W.max(), "gust": G.max(), "dir": d, "off": int(200 < d < 345), "d0": ang(u[0], w[0]),
               "d1": ang(u[-1], w[-1]), "w0": W[0], "w1": W[-1]}
        for name, (p, q) in STN.items():
            y = p * T["KTTS"] + q * T["KXMR"]
            out["lo", name], out["hi", name] = y.min(), y.max()
        return out


def history(arch, obs, width, alpha=0.0):
    """All (past forecast block, observed block) pairs out to 72 h."""
    rows, cache = [], {}
    now = obs.t[-1] if len(obs.t) else 0
    for run in sorted(arch):
        s = Series({st: {k: {t: v[k] for t, v in arch[run][st].items()} for k in ("TMP", "WSP", "GST", "WDR")}
                    for st in arch[run]},
                   maxes={st: {t - 5: v["TXN"] for t, v in arch[run][st].items() if t % 24 == 0} for st in arch[run]},
                   alpha=alpha)
        for a, b, day, i in blocks(run + 5, run + 71, width):
            if a < run + 4.9 or b > min(s.last, now) + .01:
                continue
            if a not in cache:
                cache[a] = obs.block(a, b)
            o, x = cache[a], s.block(a, b)
            if o and x:
                x.update(run=run, a=a, b=b, i=i, day=day, o=o, night=is_night(i, width))
                rows.append(x)
    return rows


def fit(rows, now, hl=0, stn="average"):
    w = np.array([.5 ** ((now - r["b"]) / 24 / hl) if hl else 1.0 for r in rows])
    T = {}
    n = max(r["i"] for r in rows) + 1
    for i in range(n):
        idx = [k for k, r in enumerate(rows) if r["i"] == i]
        if not idx:
            T[i, 0] = T[i, 1] = (0.0, 0.0)
            continue
        e = np.array([[rows[k]["o"][0] - rows[k]["lo", stn], rows[k]["o"][1] - rows[k]["hi", stn]] for k in idx])
        ww, off = w[idx], np.array([rows[k]["off"] for k in idx])
        allm = (ww[:, None] * e).sum(0) / ww.sum()
        for f in (0, 1):
            m = off == f
            if not m.any():
                T[i, f] = tuple(allm)
                continue
            days = len({rows[k]["a"] for k, q in zip(idx, m) if q})
            k = days / (days + 10)
            T[i, f] = tuple(allm + k * ((ww[m, None] * e[m]).sum(0) / ww[m].sum() - allm))

    def reg(key, j):
        X = np.array([[1, r[key], r["night"]] for r in rows], float)
        y = np.array([r["o"][j] for r in rows])
        A = (X * w[:, None]).T @ X + np.diag([0, 0, 3.0])
        return tuple(np.linalg.solve(A, (X * w[:, None]).T @ y))
    return {"T": T, "s": reg("wind", 2), "p": reg("gust", 3)}


def predict(c, x, i, night, stn=("average", "average")):
    t = c["T"][i, x["off"]]
    return (x["lo", stn[0]] + t[0], x["hi", stn[1]] + t[1],
            c["s"][0] + c["s"][1] * x["wind"] + c["s"][2] * night,
            c["p"][0] + c["p"][1] * x["gust"] + c["p"][2] * night)


def walk_forward(rows, hl=0, stn="average"):
    """Score every run using only blocks that had finished before it. -> [(row, forecast)]"""
    out = []
    for run in sorted({r["run"] for r in rows}):
        tr = [r for r in rows if r["b"] <= run]
        if len({r["day"] for r in tr}) < 8:
            continue
        c = fit(tr, run, hl, stn)
        out += [(r, predict(c, r, r["i"], r["night"], (stn, stn))) for r in rows if r["run"] == run]
    return out


def err(pairs, since=None):
    """Mean absolute error and bias (forecast minus observed) for low, high, sustained, peak."""
    e = np.array([[f - o for f, o in zip(p, r["o"])] for r, p in pairs if since is None or r["a"] >= since])
    return (np.abs(e).mean(0), e.mean(0), len(e)) if len(e) else None


ALPHAS = {"3-hourly temperatures": 0.0, "halfway to the daily high": 0.5, "daily high": 1.0}


def daytime(pairs, width, only=None):
    """High-temperature error for blocks between 06 and 18 local: (mean absolute error, lean, count)."""
    e = [p[1] - r["o"][1] for r, p in pairs if 6 <= r["i"] * width < 18 and (only is None or (r["run"], r["a"]) in only)]
    return (float(np.mean(np.abs(e))), float(np.mean(e)), len(e)) if e else (float("nan"), float("nan"), 0)


def choose_high(arch, obs, width):
    """Which NBM high has matched the towers best? -> (name, {name: rows})"""
    sets = {n: history(arch, obs, width, a) for n, a in ALPHAS.items()}
    lo, hi = (sets[n] for n in ("3-hourly temperatures", "daily high"))
    big = {(x["run"], x["a"]) for x, y in zip(lo, hi) if abs(x["hi", "average"] - y["hi", "average"]) >= 3}
    score = {}
    for n, rows in sets.items():
        w = walk_forward(rows)
        score[n] = daytime(w, width)
        print(f"{width} h daytime highs, {n}: error {score[n][0]:.2f}, lean {score[n][1]:+.2f}, n {score[n][2]};",
              "where the two differ by 3 F or more: error %.2f, lean %+.2f, n %d" % daytime(w, width, big),
              "| all lows/highs", np.round(err(w)[0][:2], 2))
    # Halfway was best over Oct 24 - Dec 23, 2026, by little. Leave it only for a clear gain (0.1 F), so
    # that the forecast does not jump from day to day because the method changed.
    pick, best = "halfway to the daily high", min(score, key=lambda n: score[n][0])
    return (best if score[best][0] < score[pick][0] - .1 else pick), sets


def choose(rows, now):
    """Weight toward what has verified best; change from the default only for a clear gain (0.1)."""
    base = walk_forward(rows)
    if not base:
        raise RuntimeError("not enough history to test the corrections")
    b = err(base)[0]
    best = [("all days equal", "average", b[j]) for j in range(4)]
    for hn, hl in HL.items():
        for sn in STN:
            if (hn, sn) == ("all days equal", "average"):
                continue
            m = err(walk_forward(rows, hl, sn))[0]
            for j in range(4):
                if j > 1 and sn != "average":
                    continue            # wind always comes from KXMR
                if m[j] < b[j] - .1 and m[j] < best[j][2]:
                    best[j] = (hn, sn, m[j])
    fits = {(h, s): fit(rows, now, HL[h], s) for h, s, _ in best}
    c = {"T": {k: (fits[best[0][:2]]["T"][k][0], fits[best[1][:2]]["T"][k][1]) for k in fits[best[0][:2]]["T"]},
         "s": fits[best[2][:2]]["s"], "p": fits[best[3][:2]]["p"]}
    return c, best, base


# ---------------------------------------------------------------- probabilities
def half(p):
    return 1 - math.sqrt(1 - p)


class Prob:
    """6-hour and 3-hour chances from the bulletins (fractions, average of both stations)."""

    def __init__(self, nbm, short, long_):
        def avg(prod, k):
            a, b = (nbm[prod][s].get(k, {}) for s in ("KTTS", "KXMR"))
            return {t: (a[t] + b[t]) / 200 for t in a if t in b}
        self.p = avg("nbs", short)
        for prod in ("nbe", "nbx"):
            for t, v in sorted(avg(prod, long_).items()):
                e, l = t - 6, t
                if l in self.p:
                    continue
                if e in self.p:         # first half known from the 6-hour data
                    a = self.p[e]
                    rest = max(0.0, 1 - (1 - v) / (1 - a)) if a < 1 else half(v)
                    self.p[l] = (rest + half(v)) / 2
                else:
                    self.p[e] = self.p[l] = half(v)
        self.end = max(self.p) if self.p else 0

    def period(self, a, b):
        """End time of the NBM 6-hour period that overlaps the block most."""
        mid = (a + b) / 2
        return min((t for t in self.p), key=lambda t: abs(t - 3 - mid), default=None)

    def six(self, a, b):
        t = self.period(a, b)
        return self.p[t] if t is not None and abs(t - 3 - (a + b) / 2) <= 3 else None


def rain3(nbm, prob, a, b):
    """3-hour rain chance from hourly NBM, scaled to agree with the 6-hour chance; else None."""
    x, y = nbm["nbh"]["KTTS"].get("P01", {}), nbm["nbh"]["KXMR"].get("P01", {})
    h = {t: (x[t] + y[t]) / 200 for t in x if t in y}
    need = [a + 1, a + 2, a + 3]
    if any(t not in h for t in need):
        return None
    comb = lambda ts: 1 - np.prod([1 - h[t] for t in ts])  # noqa: E731
    f = []
    for t in need:
        e = min((k for k in prob.p if k >= t), default=None)
        hrs = [k for k in range(int(e) - 5, int(e) + 1) if k in h] if e is not None else []
        if len(hrs) == 6 and comb(hrs) > 0:
            f.append(prob.p[e] / comb(hrs))
    whole = prob.six(*_parent(a, b))    # a 3-hour chance cannot exceed that of its 6-hour block
    if not f or whole is None:
        return None
    return float(min(whole, comb(need) * min(1.0, np.mean(f))))


def r5(p):
    return "No data" if p is None else f"{5 * int((100 * p + 2.5) // 5)}%"


def small(q):
    return f"{q:.0f}%" if q >= .6 else "<1%"


def compass(d):
    return DIRS[int((d + 11.25) // 22.5) % 16]


# ---------------------------------------------------------------- today's table
def make_rows(width, start, end, series, coef, far, best, prob, thunder, nbm, spc_days, obs, now, spread):
    """-> list of dicts, one per block, in display order."""
    adjust = None
    recent = (obs.t >= now - 1) & np.isfinite(obs.T54) if obs is not None else np.array([False])
    if recent.any():
        # The current departure from NBM fades within about 6 hours (0.44 left after 3 h).
        t0, v0 = obs.t[recent][-1], np.nanmean(obs.T54[recent][-4:])
        t1 = max(t0, series.first)
        bl = blocks(t1, t1 + .1, width)[0]
        x = series.block(max(t1 - .5, series.first), t1 + .5) or series.block(t1, t1 + 1)
        if x:
            typ = np.mean(coef["T"][bl[3], x["off"]])
            e = v0 - (series.temp(np.array([t1]), "KTTS")[0] + series.temp(np.array([t1]), "KXMR")[0]) / 2 - typ
            adjust = lambda t: np.where(t <= t0 + 6, e * np.exp(-np.maximum(t - t0, 0) / 3.6), 0)  # noqa: E731
    out = []
    stn = (best[0][1], best[1][1]) if best else ("average", "average")
    for a, b, day, i in blocks(start, end, width):
        x = series.block(max(a, now - 1) if a < now else a, b, adjust)
        if not x:
            continue
        night = is_night(i, width)
        # Past the 3-hourly data the temperature curve runs through NBM's daily highs, so it needs the
        # corrections that were fitted to those.
        late = a >= series.smooth_after
        lo, hi, s, p = predict(far if late else coef, x, i, night, ("average", "average") if late else stn)
        if a < now and obs is not None:
            m = (obs.t >= a) & np.isfinite(obs.T54)
            if m.any():
                lo, hi = min(lo, np.nanmin(obs.T54[m])), max(hi, np.nanmax(obs.T54[m]))
        out.append({"a": a, "b": b, "day": day, "i": i, "lo": lo, "hi": hi, "s": s, "p": p, "x": x})
    L, H = [round(r["lo"]) for r in out], [round(r["hi"]) for r in out]
    for k, r in enumerate(out):
        if L[k] > H[k]:
            L[k] = H[k] = round((r["lo"] + r["hi"]) / 2)
    for k in range(len(out) - 1):       # neighbours share the temperature at the boundary
        if max(L[k], L[k + 1]) > min(H[k], H[k + 1]):
            gap = sorted([(L[k], H[k]), (L[k + 1], H[k + 1])])
            v = round((gap[0][1] + gap[1][0]) / 2)
            for j in (k, k + 1):
                L[j], H[j] = min(L[j], v), max(H[j], v)
    for k, r in enumerate(out):
        a, b, x = r["a"], r["b"], r["x"]
        mid = (a + b) / 2
        d = next((q for q in spc_days if q["start"] <= mid < q["end"]), None)
        r["severe"] = d["severe"] if d else ""
        r["L"], r["H"], pk = L[k], H[k], round(r["p"])
        q = 100 * norm.cdf((40 - L[k]) / math.hypot(spread(mid), 2.4))
        r["p40"] = "0%" if L[k] >= 50 else small(q)
        q = 100 * norm.sf((45 - pk) / PEAK_SD[width])
        if r["severe"]:
            r["p45"] = small(max(q, 5))
        else:
            r["p45"] = "0%" if pk <= 25 else small(q)
        turn = abs((x["d1"] - x["d0"] + 180) % 360 - 180)
        r["dir"] = f"{compass(x['d0'])} to {compass(x['d1'])}" if width == 6 and turn >= 60 and \
            min(x["w0"], x["w1"]) >= 5 else compass(x["dir"])
        if width == 6:
            r["rain"], r["ltg"] = r5(prob.six(a, b)), r5(thunder["6"].six(a, b))
        else:
            v = rain3(nbm, prob, a, b)
            r["rain"] = r5(v) if v is not None else r5(prob.six(*_parent(a, b))) + "*"
            t3 = thunder["3"]
            t = min(t3, key=lambda q: abs(q - 1.5 - mid), default=None)
            if t is not None and abs(t - 1.5 - mid) <= 1.5:
                r["ltg"] = r5(t3[t])
            else:                       # past the 3-hour data: the 6-hour chance, starred
                v = thunder["6"].six(*_parent(a, b))
                r["ltg"] = r5(v) + ("*" if v is not None else "")
        r["hail"] = d["hail"] if d else "No outlook"
        day = r["day"]
        r["row"] = [f"{day:%a} {day.month}/{day.day}", f"{r['i'] * width:02d}-{(r['i'] + 1) * width:02d}",
                    f"{L[k]}-{H[k]}", r["p40"], r["dir"], f"{r['s']:.0f}", f"{pk}", r["p45"], r["rain"], r["ltg"],
                    r["hail"]]
    return out


def _parent(a, b):
    """The 6-hour block that holds this 3-hour block."""
    t = from_eh(a).astimezone(ET)
    s = a - (t.hour % 6)
    return s, s + 6


# ---------------------------------------------------------------- rain and lightning record
def prob_record(arch, field, hit, first, last):
    """[(period end, forecast probability, happened)] on NBM's own 6-hour periods."""
    out = []
    for run, d in arch.items():
        for t, v in d["KTTS"].items():
            q = d["KXMR"].get(t)
            if q is None or v[field] != v[field] or q[field] != q[field] or not first <= t - 6 or t > last:
                continue
            out.append((t, (v[field] + q[field]) / 200, any(t - 6 < h <= t for h in hit.get(int((t - 6) // 6), []))))
    return out


def bucket(times):
    d = {}
    for h in times:
        d.setdefault(math.ceil(h / 6) - 1, []).append(h)     # a period is (start, end]
    return d


def prob_score(rec):
    if not rec:
        return None
    p, o = np.array([r[1] for r in rec]), np.array([float(r[2]) for r in rec])
    c = o.mean()
    rel = []
    for a, b in ((0, .05), (.05, .15), (.15, .3), (.3, .5), (.5, .7), (.7, 1.01)):
        m = (p >= a) & (p < b)
        if m.any():
            rel.append((a, min(b, 1), int(m.sum()), p[m].mean(), o[m].mean()))
    return {"n": len(rec), "events": len({r[0] for r in rec if r[2]}), "fc": p.mean(), "obs": c,
            "brier": ((p - o) ** 2).mean(), "ref": c * (1 - c), "rel": rel}
