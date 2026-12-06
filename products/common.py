"""Shared helpers for the KSC briefing graphics builders."""
import datetime as dt
import io
import time
from pathlib import Path

import requests
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"
UA = {"User-Agent": "KSC-briefing-graphics (github.com/Astromet/ksc-brief-graphics)"}

FONT_DIRS = ["/usr/share/fonts/truetype/dejavu", "/usr/share/fonts/truetype/liberation"]


def font(size, bold=False):
    names = ["DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf",
             "LiberationSans-Bold.ttf" if bold else "LiberationSans-Regular.ttf"]
    for d in FONT_DIRS:
        for n in names:
            p = Path(d) / n
            if p.exists():
                return ImageFont.truetype(str(p), size)
    return ImageFont.load_default(size)


# Hosts whose servers send an incomplete certificate chain (browsers fill the gap via the
# certificate's AIA link; requests does not). For these we verify against certifi's roots
# plus the missing intermediate, kept in assets/certs (checked to chain to a certifi root).
#  - kscweather.ksc.nasa.gov: since its Nov 2026 renewal it omits "Entrust OV TLS Issuing
#    RSA CA 2" (issued by Sectigo Public Server Authentication Root R46; valid to Dec 2027).
INCOMPLETE_CHAIN = {"kscweather.ksc.nasa.gov": "entrust_ov_tls_issuing_rsa_ca2.pem"}
_bundles = {}


def _ca_bundle(host):
    if host not in _bundles:
        import certifi
        import tempfile
        f = tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False)
        f.write(Path(certifi.where()).read_text() + "\n" + (ASSETS / "certs" / INCOMPLETE_CHAIN[host]).read_text())
        f.close()
        _bundles[host] = f.name
    return _bundles[host]


def get(url, tries=3, timeout=60, **kw):
    last = None
    for i in range(tries):
        try:
            host = url.split("/")[2].split(":")[0] if "://" in url else ""
            if host in INCOMPLETE_CHAIN and "verify" not in kw:
                kw["verify"] = _ca_bundle(host)
            r = requests.get(url, headers=UA, timeout=timeout, **kw)
            if r.status_code == 200:
                return r
            last = RuntimeError(f"HTTP {r.status_code} for {url}")
            if r.status_code == 404:
                break
        except requests.RequestException as e:
            last = e
        time.sleep(3 * (i + 1))
    raise last


def latest_first_gif(data, lead_ms=60):
    """Animated GIF -> the same loop with a copy of its newest (last) frame put first.
    PowerPoint shows, and PDF export prints, an animated GIF's first frame, which in a time
    lapse is the oldest; with the newest frame first the printout shows the latest image,
    while the loop still plays oldest -> newest (the brief copy just extends the hold on
    the newest frame). Returns None for a still image; unchanged if already done."""
    im = Image.open(io.BytesIO(data))
    n = getattr(im, "n_frames", 1)
    if im.format != "GIF" or n < 2:
        return None
    frames, durs = [], []
    for i in range(n):
        im.seek(i)
        frames.append(im.convert("RGB"))
        durs.append(im.info.get("duration") or 100)
    if frames[0].tobytes() == frames[-1].tobytes():
        return data
    frames = [frames[-1]] + frames
    durs = [lead_ms] + durs
    pal = [f.quantize(colors=255, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE) for f in frames]
    buf = io.BytesIO()
    pal[0].save(buf, format="GIF", save_all=True, append_images=pal[1:], duration=durs, loop=0,
                optimize=False)
    return buf.getvalue()


def get_image(url):
    return Image.open(io.BytesIO(get(url).content))


def now_utc():
    return dt.datetime.now(dt.timezone.utc)


def now_local():
    """Eastern time (KSC)."""
    from zoneinfo import ZoneInfo
    return dt.datetime.now(ZoneInfo("America/New_York"))


def now_label(draw, x, y_bottom, text="NOW", color=(224, 0, 0), size=22, pad=6, box=True):
    """Boxed label centered on x, sitting with its bottom edge at y_bottom."""
    f = font(size, bold=True)
    l, t, r, b = draw.textbbox((0, 0), text, font=f)
    w, h = r - l, b - t
    x0, y0 = x - w / 2 - pad, y_bottom - h - 2 * pad
    if box:
        draw.rectangle([x0, y0, x0 + w + 2 * pad, y_bottom], fill="white", outline=color, width=2)
    draw.text((x0 + pad - l, y0 + pad - t), text, font=f, fill=color)


def save_png(img, path):
    img.save(path, optimize=True)
