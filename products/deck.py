"""Build a ready-to-present copy of the briefing deck with every linked picture's
current image saved inside it.

The template (assets/deck_template.pptx) keeps its links, so the downloaded copy
still refreshes itself when PowerPoint is allowed to; the embedded images just
make it current even when links are blocked or the computer is offline.
"""
import io
import json
import time
import posixpath
import re
import zipfile

from PIL import Image

import datetime as dt

import requests

from .common import ASSETS, UA, get, latest_first_gif, now_local

BASE = "https://astromet.github.io/ksc-brief-graphics/"
OUT_NAME = "KSC_Morning_Brief.pptx"
REL_RE = re.compile(r"<Relationship\b[^>]*?/>")
BLIP_RE = re.compile(r'<a:blip r:embed="([^"]+)" r:link="([^"]+)"')
LINK_ONLY_RE = re.compile(r'<a:blip r:link="([^"]+)"')
IMG_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/image"
MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"
FMT = {".png": "PNG", ".gif": "GIF", ".jpg": "JPEG", ".jpeg": "JPEG"}


def _attr(tag, name):
    m = re.search(rf'\b{name}="([^"]*)"', tag)
    return m.group(1) if m else None


# ---------------------------------------------------------------- GFS map slides
GFS_RE = re.compile(r"https://mag\.ncep\.noaa\.gov/data/gfs/(\d{2})/west-atl/10m_wnd_precip/"
                    r"gfs_west-atl_(\d{3})_10m_wnd_precip\.gif")
GFS_URL = ("https://mag.ncep.noaa.gov/data/gfs/{cc:02d}/west-atl/10m_wnd_precip/"
           "gfs_west-atl_{fff:03d}_10m_wnd_precip.gif")
_GFS_INIT = [None]  # run used for the GFS slides (set by _gfs_slides)
_GFS_DAY = {}       # slide file -> valid date of its GFS map (this build)
WEEKDAYS = "Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday"


NOMADS_IDX = ("https://nomads.ncep.noaa.gov/pub/data/nccf/com/gfs/prod/gfs.{ymd}/{cc:02d}/atmos/"
              "gfs.t{cc:02d}z.pgrb2.0p25.f{fff:03d}.idx")


def _gfs_run(day, n_days=6):
    """Newest GFS run on NOMADS that can show 18Z on `day` (UTC date) for all n_days maps."""
    v18 = dt.datetime(day.year, day.month, day.day, 18, tzinfo=dt.timezone.utc)
    for back in range(0, 30, 6):
        init = (v18 - dt.timedelta(hours=6 + back)).replace(minute=0)
        init = init.replace(hour=init.hour - init.hour % 6)
        f0 = int((v18 - init).total_seconds() // 3600)
        ok = True
        for fff in (f0, f0 + 24 * (n_days - 1)):  # first and last map must both be posted
            status = None
            for attempt in range(3):  # NOMADS sometimes times out; try again
                try:
                    status = requests.head(NOMADS_IDX.format(ymd=f"{init:%Y%m%d}", cc=init.hour, fff=fff),
                                           headers=UA, timeout=30, allow_redirects=True).status_code
                    break
                except Exception:  # noqa: BLE001
                    time.sleep(5 * (attempt + 1))
            if status != 200:
                ok = False
                break
        if ok:
            return init
    return None


def _gfs_slides(files, order, out=None):
    """Point each GFS map at the newest run's image valid 18Z on its day, and retitle the slides.
    If NCEP can't be reached, use our last published map for that day (with thickness), or
    else the expected MAG image for the latest run, so every slide still shows its own day."""
    gfs = []
    for name in order:
        rels_name = posixpath.join("ppt/slides/_rels", posixpath.basename(name) + ".rels")
        rels = files.get(rels_name, b"").decode("utf-8")
        if GFS_RE.search(rels):
            gfs.append((name, rels_name))
    if not gfs:
        return "no GFS slides"
    today = now_local().date()
    init = _gfs_run(today, len(gfs))
    prev = {}
    if init is None and out is not None:
        try:
            meta = json.loads((out / "gfs_slides.json").read_text())
            prev = {v["valid"]: f"gfs_map_s{k}.png" for k, v in meta.items() if (out / f"gfs_map_s{k}.png").exists()}
        except Exception:  # noqa: BLE001
            prev = {}
        now = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=5)
        guess = now.replace(hour=now.hour - now.hour % 6, minute=0, second=0, microsecond=0)
    for i, (name, rels_name) in enumerate(gfs):
        day = today + dt.timedelta(days=i)
        label = "This Afternoon" if i == 0 else "Tomorrow Afternoon" if i == 1 else f"{day:%A} Afternoon"
        xml = files[name].decode("utf-8")
        xml = re.sub(rf"(GFS Model\s*:\s*)(?:This|Tomorrow|{WEEKDAYS}) Afternoon", rf"\g<1>{label}", xml, count=1)
        files[name] = xml.encode("utf-8")
        v18 = dt.datetime(day.year, day.month, day.day, 18, tzinfo=dt.timezone.utc)
        rels = files[rels_name].decode("utf-8")
        if init:
            fff = int((v18 - init).total_seconds() // 3600)
            files[rels_name] = GFS_RE.sub(GFS_URL.format(cc=init.hour, fff=fff), rels).encode("utf-8")
            _GFS_DAY[posixpath.basename(name)] = f"{day:%Y-%m-%d}"
        elif f"{day:%Y-%m-%d}" in prev:
            files[rels_name] = GFS_RE.sub(BASE + prev[f"{day:%Y-%m-%d}"], rels).encode("utf-8")
        else:
            fff = int((v18 - guess).total_seconds() // 3600)
            files[rels_name] = GFS_RE.sub(GFS_URL.format(cc=guess.hour, fff=fff), rels).encode("utf-8")
    _GFS_INIT[0] = init
    return (f"GFS {init:%d/%HZ} run" if init else
            f"GFS run not verified; used {sum(f'{today + dt.timedelta(days=i):%Y-%m-%d}' in prev for i in range(len(gfs)))}"
            f" previous maps")


def _slide_order(files):
    pres = files["ppt/presentation.xml"].decode("utf-8")
    rels = files["ppt/_rels/presentation.xml.rels"].decode("utf-8")
    tgt = {_attr(t, "Id"): _attr(t, "Target") for t in REL_RE.findall(rels)}
    return ["ppt/" + tgt[r] for r in re.findall(r'<p:sldId [^>]*r:id="([^"]+)"', pres)]


def _peak_wind(files, out):
    """Write the KSC peak wind into the slide whose table has the 'KSC Peak Wind' row."""
    import json
    value = "M"
    try:
        pw = json.loads((out / "ksc_peak_wind.json").read_text())
        upd = dt.datetime.strptime(pw["updated"], "%Y-%m-%d %H:%MZ").replace(tzinfo=dt.timezone.utc)
        if "kt" in pw and dt.datetime.now(dt.timezone.utc) - upd < dt.timedelta(hours=3):
            value = f"{pw['kt']} KT"
    except Exception:  # noqa: BLE001
        pass
    temps = "M/M \u00b0F"
    try:
        if dt.datetime.now(dt.timezone.utc) - upd < dt.timedelta(hours=3) and "tmax_f" in pw:
            temps = f"{pw['tmax_f']}/{pw['tmin_f']} \u00b0F"
    except Exception:  # noqa: BLE001
        pass
    rain = "M"
    try:
        rj = json.loads((out / "ksc_rain.json").read_text())
        rupd = dt.datetime.strptime(rj["updated"], "%Y-%m-%d %H:%MZ").replace(tzinfo=dt.timezone.utc)
        if "inches" in rj and dt.datetime.now(dt.timezone.utc) - rupd < dt.timedelta(hours=3):
            rain = f"{rj['inches']:.2f}"
    except Exception:  # noqa: BLE001
        pass
    pwat = "M"
    stale_snd = False
    try:
        sj0 = json.loads((out / "ksc_sounding.json").read_text())
        if sj0.get("obs_time"):
            t_obs = dt.datetime.strptime(sj0["obs_time"], "%Y-%m-%dT%H:%MZ").replace(tzinfo=dt.timezone.utc)
            stale_snd = dt.datetime.now(dt.timezone.utc) - t_obs > dt.timedelta(hours=12)
    except Exception:  # noqa: BLE001
        pass
    try:
        sj = json.loads((out / "ksc_sounding.json").read_text())
        supd = dt.datetime.strptime(sj["updated"], "%Y-%m-%d %H:%MZ").replace(tzinfo=dt.timezone.utc)
        if "pw_in" in sj and dt.datetime.now(dt.timezone.utc) - supd < dt.timedelta(hours=3):
            pwat = f"{sj['pw_in']:.2f} in"
    except Exception:  # noqa: BLE001
        pass
    normals = "M/M \u00b0F"
    records = {"rec_hi": "M", "rec_lo": "M", "sunrise": "M", "sunset": "M"}
    try:
        nj = json.loads((out / "mlb_normals.json").read_text())
        nupd = dt.datetime.strptime(nj["updated"], "%Y-%m-%d %H:%MZ").replace(tzinfo=dt.timezone.utc)
        if dt.datetime.now(dt.timezone.utc) - nupd < dt.timedelta(hours=6):
            normals = f"{nj['normal_hi']}/{nj['normal_lo']} \u00b0F"
            for key in ("rec_hi", "rec_lo"):
                if key in nj:
                    records[key] = f"{nj[key]} \u00b0F ({', '.join(nj[key + '_years'])})"
            for key in ("sunrise", "sunset"):
                if key in nj:
                    records[key] = nj[key]
    except Exception:  # noqa: BLE001
        pass
    for name in [n for n in files if re.match(r"ppt/slides/slide\d+\.xml$", n)]:
        xml = files[name].decode("utf-8")
        if "Melbourne NWS" in xml:
            xml = re.sub("(<a:t>)nn/nn \u00b0F(</a:t>)", lambda m: f"{m.group(1)}{normals}{m.group(2)}", xml, count=1)
            xml = re.sub("(<a:t>)rh \u00b0F(</a:t>)", lambda m: f"{m.group(1)}{records['rec_hi']}{m.group(2)}", xml, count=1)
            xml = re.sub("(<a:t>)rl \u00b0F(</a:t>)", lambda m: f"{m.group(1)}{records['rec_lo']}{m.group(2)}", xml, count=1)
            xml = re.sub("(<a:t>)sr time(</a:t>)", lambda m: f"{m.group(1)}{records['sunrise']}{m.group(2)}", xml, count=1)
            xml = re.sub("(<a:t>)ss time(</a:t>)", lambda m: f"{m.group(1)}{records['sunset']}{m.group(2)}", xml, count=1)
            files[name] = xml.encode("utf-8")
        if "Stale Sounding Stamp" in xml and not stale_snd:
            # the big red "Stale Sounding" stamp only stays when the sounding is > 12 h old
            xml = re.sub(r'<p:sp><p:nvSpPr><p:cNvPr id="\d+" name="Stale Sounding Stamp"/>.*?</p:sp>', "", xml, flags=re.S)
            files[name] = xml.encode("utf-8")
        if "Precipitable Water =" in xml:
            xml = re.sub(r"(<a:t>)x\.xx in(</a:t>)", lambda m: f"{m.group(1)}{pwat}{m.group(2)}", xml, count=1)
            files[name] = xml.encode("utf-8")
    for name in [n for n in files if re.match(r"ppt/slides/slide\d+\.xml$", n)]:
        xml = files[name].decode("utf-8")
        if "Rainfall" in xml:
            xml = re.sub("(<a:t>)x\\.xx(\u201d</a:t>)", lambda m: f"{m.group(1)}{rain}{m.group(2)}", xml, count=1)
            files[name] = xml.encode("utf-8")
        if "High/Low" in xml or "Max/Min" in xml:
            xml = re.sub("(<a:t>)xx/xx (?:\u00b0)?F(</a:t>)", lambda m: f"{m.group(1)}{temps}{m.group(2)}", xml, count=1)
            files[name] = xml.encode("utf-8")
        if "Peak Wind" not in xml:
            continue
        new, c = re.subn(r"(<a:t>)xx KT(</a:t>)", lambda m: f"{m.group(1)}{value}{m.group(2)}", xml, count=1)
        if c:
            files[name] = new.encode("utf-8")
            return f"{value}, temps {temps}, rain {rain}, PW {pwat}, MLB normal {normals}, records {records['rec_hi']} / {records['rec_lo']}, sun {records['sunrise']}-{records['sunset']}"
    return value + " (cell not found)"


def _convert(data, ext):
    """Return image bytes in the format implied by ext (keeps animation for GIF)."""
    im = Image.open(io.BytesIO(data))
    want = FMT.get(ext)
    if want is None or im.format == want:
        return data
    buf = io.BytesIO()
    if want == "GIF" and getattr(im, "n_frames", 1) > 1:
        im.save(buf, "GIF", save_all=True, loop=0)
    elif want == "JPEG":
        im.convert("RGB").save(buf, "JPEG", quality=90)
    else:
        im.seek(0)
        im.convert("RGBA" if want == "PNG" else "RGB").save(buf, want)
    return buf.getvalue()


def build(out):
    src = zipfile.ZipFile(ASSETS / "deck_template.pptx")
    files = {n: src.read(n) for n in src.namelist()}
    cache, ok, failed, thick_ok, thick_urls, loops, rehost = {}, 0, [], [], set(), [], {}
    gfs_note = _gfs_slides(files, _slide_order(files), out)
    gfs_meta = {}

    def fetch(url):
        if url not in cache:
            try:
                m = GFS_RE.fullmatch(url)
                data = None
                if m and _GFS_INIT[0] is not None and int(m.group(1)) == _GFS_INIT[0].hour:
                    try:  # draw our own GFS surface map from NOMADS data (gfs_map.py)
                        from .gfs_map import render
                        data = render(_GFS_INIT[0], int(m.group(2)))
                        thick_ok.append(m.group(2))
                        thick_urls.add(url)
                    except Exception as e:  # noqa: BLE001
                        failed.append(f"GFS map F{m.group(2)}: {type(e).__name__}: {str(e)[:80]}")
                if data is None:
                    if url.startswith(BASE):
                        data = (out / url[len(BASE):].split("?")[0]).read_bytes()
                    else:
                        data = get(url, tries=2, timeout=40).content
                Image.open(io.BytesIO(data)).verify()
                # time lapses: newest frame first, so a PDF of the deck shows the latest
                # image (PowerPoint prints an animated GIF's first frame). Our own loops are
                # rewritten in place; external ones are re-hosted with ours and their links
                # pointed there, since PowerPoint re-reads linked pictures on open
                try:
                    lf = latest_first_gif(data)
                except Exception as e:  # noqa: BLE001
                    lf = None
                    failed.append(f"latest-first {url.rsplit('/', 1)[-1]}: {type(e).__name__}")
                if lf is not None:
                    loops.append(url.split("?")[0].rsplit("/", 1)[-1])
                    if lf is not data:
                        data = lf
                        if url.startswith(BASE):
                            (out / url[len(BASE):].split("?")[0]).write_bytes(lf)
                    if not url.startswith(BASE):
                        pub = "live_" + re.sub(r"[^A-Za-z0-9_.-]", "_", url.split("?")[0].rsplit("/", 1)[-1])
                        (out / pub).write_bytes(data)
                        rehost[url] = pub
                cache[url] = data
            except Exception as e:  # noqa: BLE001
                cache[url] = None
                failed.append(f"{url.rsplit('/', 1)[-1]}: {type(e).__name__}")
        return cache[url]

    for name in sorted(n for n in files if re.match(r"ppt/slides/slide\d+\.xml$", n)):
        rels_name = posixpath.join(posixpath.dirname(name), "_rels", posixpath.basename(name) + ".rels")
        if rels_name not in files:
            continue
        xml = files[name].decode("utf-8")
        rels = files[rels_name].decode("utf-8")
        tags = {_attr(t, "Id"): t for t in REL_RE.findall(rels)}
        slide_no = re.search(r"slide(\d+)\.xml", name).group(1)
        for embed_id, link_id in BLIP_RE.findall(xml):
            etag, ltag = tags.get(embed_id), tags.get(link_id)
            if not etag or not ltag or _attr(ltag, "TargetMode") != "External":
                continue
            link_url = _attr(ltag, "Target").replace("&amp;", "&")
            data = fetch(link_url)
            if data is None:
                continue
            if link_url in rehost:  # external time lapse, re-hosted newest-first
                new_ltag = ltag.replace(f'Target="{_attr(ltag, "Target")}"', f'Target="{BASE}{rehost[link_url]}"')
                rels = rels.replace(ltag, new_ltag)
                tags[link_id] = ltag = new_ltag
            if link_url in thick_urls:
                # PowerPoint re-reads linked pictures when the file opens, so point the
                # link at our published map instead of the plain MAG map
                pub = f"gfs_map_s{slide_no}.png"
                (out / pub).write_bytes(data)
                if posixpath.basename(name) in _GFS_DAY:
                    gfs_meta[slide_no] = {"valid": _GFS_DAY[posixpath.basename(name)],
                                          "init": f"{_GFS_INIT[0]:%Y-%m-%dT%HZ}"}
                new_ltag = ltag.replace(f'Target="{_attr(ltag, "Target")}"', f'Target="{BASE}{pub}"')
                rels = rels.replace(ltag, new_ltag)
                tags[link_id] = ltag = new_ltag
            old = _attr(etag, "Target")
            ext = posixpath.splitext(old)[1].lower()
            try:
                data = _convert(data, ext)
            except Exception as e:  # noqa: BLE001
                failed.append(f"convert {old}: {e}")
                continue
            # give every picture its own media file (some fallbacks are shared)
            new = f"../media/live_s{slide_no}_{embed_id}{ext}"
            files[posixpath.normpath(posixpath.join("ppt/slides", new))] = data
            new_tag = etag.replace(f'Target="{old}"', f'Target="{new}"')
            rels = rels.replace(etag, new_tag)
            tags[embed_id] = new_tag
            ok += 1
        # pictures that are link-only (no saved image): add an embedded copy
        added = {}
        for link_id in sorted(set(LINK_ONLY_RE.findall(xml))):
            ltag = tags.get(link_id)
            if not ltag or _attr(ltag, "TargetMode") != "External":
                continue
            lurl = _attr(ltag, "Target").replace("&amp;", "&")
            data = fetch(lurl)
            if data is None:
                continue
            if lurl in rehost:  # external time lapse, re-hosted newest-first
                new_ltag = ltag.replace(f'Target="{_attr(ltag, "Target")}"', f'Target="{BASE}{rehost[lurl]}"')
                rels = rels.replace(ltag, new_ltag)
                tags[link_id] = ltag = new_ltag
            ext = {"PNG": ".png", "GIF": ".gif", "JPEG": ".jpg"}.get(Image.open(io.BytesIO(data)).format)
            if not ext:
                continue
            new_id = f"rIdLive{link_id}"
            target = f"../media/live_s{slide_no}_{new_id}{ext}"
            files[posixpath.normpath(posixpath.join("ppt/slides", target))] = data
            rels = rels.replace("</Relationships>", f'<Relationship Id="{new_id}" Type="{IMG_REL}" '
                                                    f'Target="{target}"/></Relationships>')
            added[link_id] = new_id
            ok += 1
        if added:
            xml = LINK_ONLY_RE.sub(lambda m: f'<a:blip r:embed="{added[m.group(1)]}" r:link="{m.group(1)}"'
                                   if m.group(1) in added else m.group(0), xml)
            files[name] = xml.encode("utf-8")
        files[rels_name] = rels.encode("utf-8")

    if gfs_meta:  # remember which day each published GFS map shows (fallback when NCEP is down)
        (out / "gfs_slides.json").write_text(json.dumps(gfs_meta, indent=1))

    # title slide date
    s1 = "ppt/slides/slide1.xml"
    today = now_local()
    files[s1] = re.sub(rf"<a:t>\d{{1,2}} (?:{MONTHS}) \d{{4}}</a:t>".encode(),
                       f"<a:t>{today.day} {today:%B %Y}</a:t>".encode(), files[s1], count=1)

    # KSC peak wind (prior 24 h, KSC-side towers) into the observations table; "M" if missing
    peak_note = _peak_wind(files, out)

    # drop media no longer referenced by any relationship
    used = set()
    for n, b in files.items():
        if n.endswith(".rels"):
            base = posixpath.dirname(posixpath.dirname(n))
            for t in REL_RE.findall(b.decode("utf-8", "ignore")):
                if _attr(t, "TargetMode") != "External" and _attr(t, "Target"):
                    used.add(posixpath.normpath(posixpath.join(base, _attr(t, "Target"))))
    for n in [n for n in files if n.startswith("ppt/media/") and n not in used]:
        del files[n]

    ct = files["[Content_Types].xml"].decode("utf-8")
    for ext, mime in (("png", "image/png"), ("gif", "image/gif"), ("jpg", "image/jpeg")):
        if f'Extension="{ext}"' not in ct:
            ct = ct.replace("<Default ", f'<Default Extension="{ext}" ContentType="{mime}"/><Default ', 1)
    files["[Content_Types].xml"] = ct.encode("utf-8")

    order = ["[Content_Types].xml"] + [n for n in files if n != "[Content_Types].xml"]
    tmp = out / (OUT_NAME + ".tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for n in order:
            z.writestr(n, files[n], compress_type=zipfile.ZIP_STORED if n.endswith((".gif", ".png", ".jpg", ".jpeg"))
                       else zipfile.ZIP_DEFLATED)
    tmp.replace(out / OUT_NAME)
    note = f"{ok} pictures refreshed ({len(loops)} loops newest-first); {gfs_note}; {len(thick_ok)} GFS maps drawn; peak wind {peak_note}"
    if failed:
        note += f"; kept previous image for: {', '.join(failed[:8])}"
    return note
