"""KSC 39B Exposure: 7-day exposure forecast for Launch Complex 39B.

    python -m exposure.run STATE_DIR

STATE_DIR is a copy of the exposure-out branch. It receives KSC_39B_Exposure.pptx, README.md (the written
summary), forecast.json, history/ (every issued forecast, used for "Biggest changes") and towers.csv.gz."""
import datetime as dt
import json
import re
import shutil
import sys
import time
import traceback
import warnings
from pathlib import Path

import numpy as np

from products.common import now_utc

from . import model as M
from . import slides
from . import sources as S

DAYS = 60
NAMES = ["Low temp (°F)", "High temp (°F)", "Sustained wind (kt)", "Peak wind (kt)"]
FC = "KSC_39B_Exposure.pptx"


def merged(nbm):
    """NBS, then NBE and NBX beyond its end."""
    f, maxes, xnd = {}, {}, {}
    for st in S.STATIONS:
        f[st] = {k: dict(nbm["nbs"][st][k]) for k in ("TMP", "WSP", "GST", "WDR")}
        last = max(f[st]["TMP"])
        maxes[st] = {}
        for prod in ("nbs", "nbe", "nbx"):
            for k in ("TMP", "WSP", "GST", "WDR"):
                for t, v in nbm[prod][st].get(k, {}).items():
                    if t > last and t not in f[st][k]:
                        f[st][k][t] = v
            for t, v in nbm[prod][st].get("TXN", {}).items():
                if S.from_eh(t).hour == 0:
                    maxes[st].setdefault(t - 5, v)      # daytime high, placed at 19Z
            for t, v in nbm[prod][st].get("XND", {}).items():
                xnd.setdefault(t, []).append(v)
    return f, maxes, last, {t: float(np.mean(v)) for t, v in xnd.items()}


def save_fit(path, now, coef, far, high):
    pack = lambda c: {"T": {f"{i},{f}": list(map(float, v)) for (i, f), v in c["T"].items()},  # noqa: E731
                      "s": list(map(float, c["s"])), "p": list(map(float, c["p"]))}
    path.write_text(json.dumps({"fitted": f"{now:%Y-%m-%d}", "high": high, "coef": {w: pack(coef[w]) for w in coef},
                                "far": {w: pack(far[w]) for w in far}}))


def load_fit(path):
    """The corrections from the last good run -> (date, coef, far, high), or None."""
    try:
        j = json.loads(path.read_text())
        un = lambda c: {"T": {tuple(map(int, k.split(","))): tuple(v) for k, v in c["T"].items()},  # noqa: E731
                        "s": tuple(c["s"]), "p": tuple(c["p"])}
        return (j["fitted"], {int(w): un(c) for w, c in j["coef"].items()}, {int(w): un(c) for w, c in j["far"].items()},
                {int(w): h for w, h in j["high"].items()})
    except Exception:  # noqa: BLE001
        return None


def keep_spc(path, days, notes, now):
    """Fill periods whose outlook could not be read from the last outlooks that were, up to 36 h old, so that a
    severe risk never disappears from the forecast just because SPC's site was unreachable."""
    if notes:
        try:
            j = json.loads(path.read_text())
            old = [d for d in j["days"] if d["end"] > now and now - d.get("read", j["read"]) < 36 and
                   not any(e["start"] < d["end"] - 1 and d["start"] + 1 < e["end"] for e in days)]
            if old:
                notes = [f"{', '.join(x.split(':')[0] for x in notes)} could not be read; the outlooks read "
                         f"{S.from_eh(old[0].get('read', j['read'])).astimezone(M.ET):%b %-d %H:%M} were used"]
                days = sorted(days + [d | {"read": d.get("read", j["read"])} for d in old], key=lambda d: d["start"])
        except Exception as e:  # noqa: BLE001
            print("no saved SPC outlooks:", e)
    if days:
        path.write_text(json.dumps({"read": now, "days": days}, ensure_ascii=False))
    return days, notes


def find_prior(folder, now, cycle):
    """What "Biggest changes" compares with. The early-morning forecast compares with the previous morning's
    (the full day-to-day picture); later ones with the last forecast from an earlier NBM run."""
    past = []
    for p in sorted(folder.glob("*.json")):
        j = json.loads(p.read_text())
        t = dt.datetime.fromisoformat(j["issued"].replace("Z", "+00:00"))
        if now - t > dt.timedelta(days=120):
            p.unlink()
        elif j["nbm"] < f"{cycle:%Y-%m-%d %HZ}" and now - t <= dt.timedelta(days=4):
            past.append((t, j))
    early = lambda t: 4 <= t.astimezone(M.ET).hour < 9  # noqa: E731
    if early(now):
        m = [(t, j) for t, j in past if early(t) and t.astimezone(M.ET).date() < now.astimezone(M.ET).date()]
        past = m or past
    return max(past, key=lambda x: x[0])[1] if past else None


def whole(rows, now, end):
    """The table starts soon, has no holes and reaches its last day. (The number of blocks is no guide: late in
    the evening today's are already over.)"""
    return bool(rows) and rows[0]["a"] <= now + 7 and rows[-1]["b"] >= end - .1 and \
        all(abs(p["b"] - q["a"]) < .1 for p, q in zip(rows, rows[1:]))


def num(x):
    m = re.search(r"\d+", x)
    return int(m.group()) if m and "<1" not in x and x not in ("Near 0", "No outlook", "No data") else 0


RISK = {"": "None", "MRGL": "Marginal", "SLGT": "Slight", "ENH": "Enhanced", "MDT": "Moderate", "HIGH": "High",
        "D4-8": "Severe area", "?": "Severe risk"}


def prior_risk(prior):
    """{(date, time): SPC severe risk at the pad}. Forecasts saved before Dec 23, 2026 did not record it, so
    there it is read from the 5% gust minimum and the any-severe wording ("?" = category unknown)."""
    sev = prior.get("severe6")
    return {(r[0], r[1]): sev[k] if sev else ("?" if "≤" in r[10] or r[7] == "5%" else "")
            for k, r in enumerate(prior["rows6"])}


def same_risk(a, b):
    """True when nothing about SPC's severe risk changed. "?" and the Day 4-8 areas have no category."""
    return bool(a) == bool(b) and (a == b or bool({"?", "D4-8"} & {a, b}))


def biggest_changes(prior, rows):
    """At most 12 rows [name, date, time, prior, now], grouped by element, most important first."""
    old = {(r[0], r[1]): r for r in prior["rows6"]}
    risk = prior_risk(prior)
    cand, told = [], set()
    for k, r in enumerate(rows):
        n = r["row"]
        o = old.get((n[0], n[1]))
        if not o:
            continue
        soon = 1 / (1 + k / 8)
        a, b = [[int(v) for v in x[2].split("-")] for x in (o, n)]
        d = max(abs(a[0] - b[0]), abs(a[1] - b[1]))
        if d >= 3:
            cand.append((1, "Temp, 54 ft (°F)", d / 3 * soon, k, o[2], n[2]))
        for col, name, thr, grp in ((8, "Precipitation Probability", 15, 0), (9, "Lightning within 20nm Probability", 15, 4),
                                    (5, "Sustained wind, 132.5 ft (knots)", 4, 2),
                                    (6, "Peak wind, 132.5 ft (knots)", 4, 2),
                                    (3, "Probability Temp, 54 ft <40°F", 5, 1), 
                                    (7, "Peak wind, 132.5 ft >45 knots", 5, 3),
                                    (10, "Hail Probability", 5, 5)):
            if "No data" in (o[col], n[col]):
                continue
            d = abs(num(o[col]) - num(n[col]))
            if col == 10 and ("≤" in o[col]) != ("≤" in n[col]) and same_risk(risk[n[0], n[1]], r["severe"]):
                continue                # SPC only switched from an any-severe to a hail outlook, or back
            if d >= thr:
                cand.append((grp, name, d / thr * soon * (1.5 if grp in (3, 5) else 1), k, o[col], n[col]))
        was, now_ = risk[n[0], n[1]], r["severe"]
        if not same_risk(was, now_) and (r["day"], was, now_) not in told:
            told.add((r["day"], was, now_))         # once per day, at the first block it affects
            cand.append((5, "SPC severe risk", 3 * soon, k, RISK.get(was, was), RISK.get(now_, now_)))
        da, db = (M.DIRS.index(x[4].split()[-1]) * 22.5 for x in (o, n))
        if abs((da - db + 180) % 360 - 180) >= 67 and int(n[5]) >= 12:
            cand.append((2, "Wind Direction", 1.2 * soon, k, o[4], n[4]))
    total = len(cand)
    keep = sorted(sorted(cand, key=lambda c: -c[2])[:12], key=lambda c: (c[0], c[1], c[3]))
    return [[c[1], rows[c[3]]["row"][0], rows[c[3]]["row"][1], c[4], c[5]] for c in keep], total


def hazards(rows):
    """{date label: reason} for the days named in the footnotes."""
    out = {}
    for d in dict.fromkeys(r["row"][0] for r in rows):
        day = [r for r in rows if r["row"][0] == d]
        why = []
        if sum(bool(r["severe"]) for r in day) >= 2 or (len(day) == 1 and day[0]["severe"]):
            why.append("SPC severe thunderstorm risk")
        elif any(num(r["row"][7]) >= 5 for r in day if not r["severe"]):
            why.append("peak wind may exceed 45 knots")
        if any(num(r["row"][9]) >= 40 for r in day):
            why.append("lightning")
        if any(num(r["row"][3]) >= 5 for r in day):
            why.append("temperature may fall below 40°F")
        if why:
            out[d] = ", ".join(why)
    return out


def verification(yr, e7, e30):
    """The verification slide. yr = [(block, forecast)] for yesterday; e7, e30 = average errors (model.err)."""
    if not yr:
        return {"rows": [], "points": []}
    name = lambda r: f"{r['day']:%a} {r['i'] * 6:02d}-{r['i'] * 6 + 6:02d}"  # noqa: E731
    rows, miss = [], {"Temperature": [], "Sustained wind": [], "Peak wind": []}
    for r, p in yr:
        f, o = [[int(f"{v:.0f}") for v in x] for x in (p, r["o"])]      # compare the numbers as shown
        rows.append([f"{r['day']:%a} {r['day'].month}/{r['day'].day}", name(r).split()[1], f"{f[0]}-{f[1]}",
                     f"{o[0]}-{o[1]}", str(f[2]), str(o[2]), str(f[3]), str(o[3])])
        j = max((0, 1), key=lambda j: abs(f[j] - o[j]))
        miss["Temperature"].append((f[j] - o[j], name(r), ("low ", "high ")[j], f[j], o[j]))
        miss["Sustained wind"].append((f[2] - o[2], name(r), "", f[2], o[2]))
        miss["Peak wind"].append((f[3] - o[3], name(r), "", f[3], o[3]))
    points = []
    for k, (what, m) in enumerate(miss.items()):
        unit, near = ("°F", 3) if k == 0 else (" knots", 3)
        good = sum(abs(x[0]) <= near for x in m)
        d, when, end, f, o = max(m, key=lambda x: abs(x[0]))
        text = f"within {near}{unit} in {good} of {len(m)} blocks."
        if d:
            side = (("too warm", "too cool") if k == 0 else ("too high", "too low"))[d < 0]
            text += f" Largest miss {when}: {end}forecast {f}, observed {o} ({abs(d)}{unit} {side})."
        points.append((what, text))
    if e7 and e30:
        a, b = e7[0], e30[0]
        points.append(("Average error, last 7 days (last 30)",
                       f"low temp {a[0]:.1f} ({b[0]:.1f})°F, high temp {a[1]:.1f} ({b[1]:.1f})°F, "
                       f"sustained {a[2]:.1f} ({b[2]:.1f}) knots, peak {a[3]:.1f} ({b[3]:.1f}) knots."))
    return {"rows": rows, "points": points}


def peak_range(pairs, rows, days=3):
    """Footnote: how far above or below the forecast the peak wind has landed 8 times in 10, from the verified blocks.
    Strong NW winds are given separately when the table has them in the first `days` days and there are enough cases."""
    if not pairs:
        return ""
    miss = lambda q: [r["o"][3] - p[3] for r, p in q]  # noqa: E731
    text = lambda m: "{:.0f} knots below to {:.0f} above".format(*np.abs(np.percentile(m, [10, 90])))  # noqa: E731
    if len(pairs) < 60:
        return ""
    out = f" Peak wind range (8 in 10 blocks, days 1-{days}, recent weeks): {text(miss(pairs))} forecast"
    nw = [(r, p) for r, p in pairs if 290 <= r["dir"] < 350 and p[3] >= 19.5]
    first = list(dict.fromkeys(r["row"][0] for r in rows))[:days]
    shown = any(r["row"][0] in first and r["row"][4].split()[-1] in ("WNW", "NW", "NNW") and num(r["row"][6]) >= 20 for r in rows)
    if shown and len({r["a"] for r, _ in nw}) >= 15:
        out += f"; NW winds of 20+ knots: {text(miss(nw))}"
    return out + "."


def table(head, rows):
    return "\n".join(["| " + " | ".join(head) + " |", "|" + "---|" * len(head)] +
                     ["| " + " | ".join(str(c) for c in r) + " |" for r in rows])


def main():
    warnings.filterwarnings("ignore", category=RuntimeWarning)
    S.DEADLINE[0] = time.monotonic() + 480      # publish on time even if an archive is slow or down
    out = Path(sys.argv[1])
    (out / "history").mkdir(parents=True, exist_ok=True)
    now = now_utc()
    neh = S.eh(now)
    loc = now.astimezone(M.ET)
    tz = loc.tzname()
    issues = []

    cycle, nbm = S.nbm_latest()
    print("NBM", cycle)
    if neh - S.eh(cycle) > 11:
        issues.append(f"the newest complete NBM run was {cycle:%HZ} on {cycle:%b %-d}")
    spc_days, n = S.spc()
    spc_days, n = keep_spc(out / "spc.json", spc_days, n, neh)
    issues += n
    for d in spc_days:
        print("SPC", d["day"], S.from_eh(d["start"]), d["severe"] or "-", d["hail"])

    # observations and past forecasts
    obs = arch = None
    try:
        obs = M.Obs(S.towers(DAYS, out / "towers.csv.gz"))
        print("towers", len(obs.t), "records, last", S.from_eh(obs.t[-1]))
        if neh - obs.t[-1] > 2:
            issues.append(f"the newest 39B tower data are from {S.from_eh(obs.t[-1]).astimezone(M.ET):%b %-d %H:%M}")
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        issues.append(f"39B tower data could not be read ({type(e).__name__})")
    try:
        arch = S.nbm_archive(DAYS)
        print("past NBM runs", len(arch))
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        issues.append(f"past NBM runs could not be read ({type(e).__name__})")

    coef, best, base, raw, far, high = {}, {}, {}, {}, {}, {}
    for w in (6, 3):
        coef[w], best[w], far[w], high[w] = M.FALLBACK[w], None, M.FALLBACK[w], "3-hourly temperatures"
        if obs is None or not arch:
            continue
        try:
            high[w], sets = M.choose_high(arch, obs, w)
            rows = sets[high[w]]
            far[w] = M.fit(sets["daily high"], neh)
            coef[w], best[w], base[w] = M.choose(rows, neh)
            plain = {(r["run"], r["a"]): r for r in sets["3-hourly temperatures"]}
            raw[w] = [(r, (q["lo", "average"], q["hi", "average"], r["wind"], r["gust"]))
                      for r, _ in base[w] for q in [plain[r["run"], r["a"]]]]
            print(w, "h fit on", len(rows), "blocks; errors", np.round(M.err(base[w])[0], 2), best[w])
        except Exception as e:  # noqa: BLE001
            traceback.print_exc()
            issues.append(f"the {w}-hour corrections could not be refitted ({type(e).__name__})")
    if best[6] and best[3]:
        save_fit(out / "fit.json", now, coef, far, high)
    else:
        saved = load_fit(out / "fit.json")
        if saved:
            when, coef, far, high = saved
            best = {6: None, 3: None}
        issues.append(f"the corrections fitted on {when if saved else 'Dec 22, 2026'} were used instead of a fresh fit")

    # today's forecast
    f, maxes, last, xnd = merged(nbm)
    series = {w: M.Series(f, last, maxes, M.ALPHAS[high[w]]) for w in (6, 3)}
    spread = lambda t: xnd[min(xnd, key=lambda q: abs(q - t))] if xnd else 3.0  # noqa: E731
    rain, thunder6 = M.Prob(nbm, "P06", "P12"), M.Prob(nbm, "T06", "T12")
    a, b = (nbm["nbs"][s].get("T03", {}) for s in S.STATIONS)
    thunder = {"6": thunder6, "3": {t: (a[t] + b[t]) / 200 for t in a if t in b}}
    start = neh + .5
    # Always 7 dates (and 3 in the 3-hour table): once today's last block is over or no longer in NBM, as in the
    # late-evening update, today drops out and another day is added at the end.
    today = S.from_eh(max(start, max(s.first for s in series.values()) + .5)).astimezone(M.ET).date()
    until = lambda n: S.eh(dt.datetime.combine(today + dt.timedelta(days=n), dt.time(), M.ET))  # noqa: E731
    args = lambda w: (series[w], coef[w], far[w], best[w], rain, thunder, nbm, spc_days, obs, neh, spread)  # noqa: E731
    six = M.make_rows(6, start, until(7), *args(6))
    three = M.make_rows(3, start, until(3), *args(3))
    if not (whole(six, neh, until(7)) and whole(three, neh, until(3))):
        raise RuntimeError(f"incomplete forecast: {len(six)} six-hour and {len(three)} three-hour blocks")
    if n:                               # SPC could not be read in full: never let that look like "no risk"
        have = [(d["start"], d["end"]) for d in spc_days]
        for r in six + three:
            if not any(a <= (r["a"] + r["b"]) / 2 < b for a, b in have) and r["a"] < neh + 150:
                r["row"][10] = "No data"
    for r in six + three:
        print(" | ".join(r["row"]))

    # what changed since the last issued forecast
    seeds = Path(__file__).parent / "seed"
    for p in seeds.glob("*.json"):
        if not (out / "history" / p.name).exists():
            shutil.copy(p, out / "history" / p.name)
    prior = find_prior(out / "history", now, cycle)
    changes, total = biggest_changes(prior, six) if prior else ([], 0)
    label = f"{loc:%a} {loc.month}/{loc.day} {loc:%H:%M}"
    hz = hazards(six)

    # verification
    md, y0 = [], S.eh(dt.datetime.combine(loc.date() - dt.timedelta(days=1), dt.time(), M.ET))
    check = {"rows": [], "points": []}
    if base.get(6):
        yr = [(r, p) for r, p in base[6] if y0 <= r["a"] < y0 + 24 and r["a"] - r["run"] < 24]
        if yr:
            md += ["## How yesterday's guidance did", "",
                   "Corrected NBM from the run before each block, against the 39B towers.", "",
                   table(["Block", "Temp forecast", "Temp observed", "Sustained forecast / observed", "Peak forecast / observed"],
                         [[f"{r['day']:%a} {r['i'] * 6:02d}-{r['i'] * 6 + 6:02d}", f"{p[0]:.0f}-{p[1]:.0f}",
                           f"{r['o'][0]:.0f}-{r['o'][1]:.0f}", f"{p[2]:.0f} / {r['o'][2]:.0f}", f"{p[3]:.0f} / {r['o'][3]:.0f}"]
                          for r, p in yr]), ""]
        e7, e30, u30 = M.err(base[6], neh - 168), M.err(base[6], neh - 720), M.err(raw[6], neh - 720)
        try:
            check = verification(yr, e7, e30)
        except Exception as e:  # noqa: BLE001      the forecast must go out even if this slide cannot be filled
            traceback.print_exc()
            issues.append(f"the verification slide could not be filled ({type(e).__name__})")
        t30 = M.err(base[3], neh - 720) if base.get(3) else None
        if e30:
            md += ["## Longer record (6-hour blocks, out to 3 days)", "",
                   table(["Average error", "Last 7 days", "Last 30 days", "30-day lean (forecast minus observed)",
                          "Uncorrected NBM, 30 days", "3-hour blocks, 30 days"],
                         [[NAMES[j], f"{e7[0][j]:.1f}" if e7 else "-", f"{e30[0][j]:.1f}", f"{e30[1][j]:+.1f}",
                           f"{u30[0][j]:.1f}", f"{t30[0][j]:.1f}" if t30 else "-"] for j in range(4)]), ""]
            if e7:
                for j, lim in enumerate((2, 2, 3, 3)):
                    if abs(e7[1][j]) > lim:
                        md += [f"**Possible change in pattern:** {NAMES[j].lower()} has run {abs(e7[1][j]):.1f} too "
                               f"{'high' if e7[1][j] > 0 else 'low'} over the last 7 days.", ""]
    try:
        if not arch:
            raise RuntimeError("no past NBM runs")
        first, lastp = neh - 720, neh - 1
        tips, cg = M.bucket([t for t, _ in S.rain_tips(31)]), M.bucket(S.cg_strikes(30))
        sr = M.prob_score(M.prob_record(arch, "P06", tips, first, lastp))
        sl = M.prob_score(M.prob_record(arch, "T06", cg, first, lastp))
        print("rain", sr, "\nlightning", sl)
        md += ["## Rain and lightning, last 30 days", "",
               table(["", "Average NBM chance", "How often it happened", "6-hour periods with it",
                      "Brier score (lower is better)", "Always forecasting the average"],
                     [[n_, f"{x['fc']:.0%}", f"{x['obs']:.0%}", x["events"], f"{x['brier']:.3f}", f"{x['ref']:.3f}"]
                      for n_, x in (("Rain at gauges RG08/RG09", sr), ("Cloud-to-ground lightning within 20 nm", sl)) if x]), "",
               table(["NBM rain chance", "Forecasts", "How often it rained"],
                     [[f"{q[0]:.0%}-{q[1]:.0%}", q[2], f"{q[4]:.0%}"] for q in sr["rel"]]) if sr else "", "",
               "NBM rain and lightning chances are used unchanged. Few lightning periods means a weak test.", ""]
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        issues.append(f"rain and lightning could not be verified ({type(e).__name__})")
    for w in (6, 3):
        T, q = coef[w]["T"], coef[w]
        nb = 24 // w
        md += [f"## Bias corrections, {w}-hour blocks", "",
               table(["Block", "Onshore flow, low / high °F", "Offshore flow, low / high °F"],
                     [[f"{i * w:02d}-{i * w + w:02d}"] + [f"{T[i, f_][0]:+.1f} / {T[i, f_][1]:+.1f}" for f_ in (0, 1)]
                      for i in range(nb)]), "",
               f"Sustained = {q['s'][1]:.2f} x NBM wind + {q['s'][0]:.1f} kt, plus {q['s'][2]:.1f} kt from 18:00 to 06:00. "
               f"Peak = {q['p'][1]:.2f} x NBM gust + {q['p'][0]:.1f} kt, plus {q['p'][2]:.1f} kt from 18:00 to 06:00.", ""]
        if best[w]:
            md += ["Daytime highs within NBM's 3-hourly data use: " + high[w] + ". (NBM's daily high often differs from "
                   "the peak of its own 3-hourly temperatures.)", ""]
            md += ["Weighting used: " + "; ".join(f"{NAMES[j].split(' (')[0].lower()}: {x[0]}" +
                                                  (f", {x[1]}" if j < 2 else "") for j, x in enumerate(best[w])) + ".", ""]

    # slides
    ranges = {}
    for w, rows in ((6, six), (3, three)):
        try:
            ranges[w] = peak_range(base.get(w), rows)
        except Exception as e:  # noqa: BLE001      a footnote must never stop the forecast
            traceback.print_exc()
            ranges[w] = ""
        print(w, "h", ranges[w])
    iss = f"{loc:%b %-d, %Y %H:%M} {tz}"
    src = (f"Kennedy Space Center Pad 39B. Temperature at 54 ft (estimated), wind at 132.5 ft. NBM {cycle:%HZ} run corrected with "
           f"39B tower data, and SPC outlooks; issued {iss}. Rain and lightning rounded to nearest 5%. Not an official forecast.")
    if issues:
        src += " Some sources could not be read; see the notes."
    warn = (" Source problems: " + "; ".join(issues) + ".") if issues else ""
    speaker = re.sub(r"[|*#]+-*", " ", "\n".join(md))
    speaker = ("Method: NBM text bulletins for KTTS and KXMR (temperature, rain and lightning averaged; wind from KXMR), with "
               "corrections refitted each run on up to 60 days of 39B tower data (KSC Spaceport Weather Archive, not quality "
               "controlled). 54 ft temperature is estimated from the pad's 132.5 ft sensors and the 54-to-204 ft profile at Tower "
               "0313, about 2 miles inland. Peak wind is the higher of two 39B towers. After NBM's 3-hourly data end (about 72 h), "
               "6-hour values are interpolated from 12-hour data with the same corrections. Rules: below-40°F chance is 0% when the "
               "block low is 50°F or higher; peak wind >45 knots is 0% when the forecast peak is 25 knots or lower, but at least 5% "
               "when the pad is inside an SPC severe risk. Gust chances may understate thunderstorm downbursts. 0% after rounding "
               "does not mean impossible. SPC hail is the daily chance of 1 inch hail within 25 miles." + warn + "\n\n" + speaker)
    notes = {
        "check": ("Kennedy Space Center Pad 39B. Forecast: corrected NBM from the run before each block, refitted from past data only, "
                  "so it can differ slightly from the forecast issued. Observed: 39B towers, not quality controlled; 54 ft "
                  f"temperature is estimated. All times {tz}." + (" Verification data could not be read." if not check["rows"] else "")),
        "changes": ("Kennedy Space Center Pad 39B. " +
                    (f"Compares the 6-hour forecasts as issued: {prior['label']} (NBM {prior['nbm'].split()[-1]}) and {label} "
                     f"(NBM {cycle:%HZ}). " if prior else f"Issued {label} (NBM {cycle:%HZ}); no forecast from an earlier NBM "
                     "run is on file to compare with. ") +
                    (f"Showing the 12 most important of {total} changes. " if total > 12 else "") +
                    f"All times {tz}. Not an official forecast."),
        "speaker_changes": "A change is listed when it reaches about 3°F, 4 knots or 15 percentage points in rain or lightning, "
                           "or when the wind direction or SPC risk shifts. Smaller changes are in the tables that follow." + warn,
        "six": "6-hour blocks. " + src, "three": "3-hour blocks. " + src + " Lightning is per 3 hours, so it reads lower than "
                                                                           "in the 6-hour table.",
        "star": " *Chance for the whole 6-hour period, shown in both of its 3-hour blocks.",
        "severe": " Peak wind above 45 knots is at least 5% where SPC has a severe risk; hail of ≤5% covers all severe weather.",
        "range_six": ranges[6], "range_three": ranges[3], "speaker": speaker}
    slides.build(out / FC, tz, check, changes, prior["label"].split(" ", 1)[0] + " " + prior["label"].split()[-1] if prior else "",
                 six, three, hz, notes)

    # records
    rec = {"issued": f"{now:%Y-%m-%dT%H:%M:%SZ}", "label": label, "nbm": f"{cycle:%Y-%m-%d %HZ}", "year": loc.year,
           "rows6": [r["row"] for r in six],
           "severe6": [r["severe"] for r in six], "rows3": [r["row"] for r in three]}
    (out / "history" / f"{loc:%Y-%m-%d_%H%M}.json").write_text(json.dumps(rec, ensure_ascii=False))
    (out / "forecast.json").write_text(json.dumps(rec | {"issues": issues}, ensure_ascii=False, indent=1))
    head = slides.HEAD
    link = "https://github.com/Astromet/ksc-brief-graphics/raw/exposure-out/" + FC
    page = ["# KSC 39B Exposure", "", f"Issued {iss} from the NBM {cycle:%HZ} run. **[Download the PowerPoint]({link})**", "",
            "Not an official forecast.", ""]
    if issues:
        page += ["**Source problems:** " + "; ".join(issues) + ".", ""]
    page += ["## Biggest changes" + (f" since {prior['label']}" if prior else ""), "",
             table(["What", "Date", f"Time ({tz})", "Prior", "Now"], changes) if changes else
             ("No significant changes." if prior else "No earlier forecast is on file to compare with."), ""]
    for name, rows in (("6-hour forecast", six), ("3-hour forecast, days 1-3", three)):
        page += [f"## {name}", "", table([h.format(tz=tz).replace("\n", " ") for h in head],
                                         [[c.replace("*", "\\*").replace("<", "&lt;") for c in r["row"]] for r in rows]), ""]
    (out / "README.md").write_text("\n".join(page + md))
    print("done;", len(changes), "changes;", "issues:", issues or "none")


if __name__ == "__main__":
    main()
