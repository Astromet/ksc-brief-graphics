"""KSC_39B_Exposure.pptx: verification of yesterday, biggest changes, 7 days in 6-hour blocks, 3 days in 3-hour blocks."""

from pathlib import Path

from lxml import etree
from pptx import Presentation

from pptx.dml.color import RGBColor
from pptx.enum.dml import MSO_THEME_COLOR
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.oxml.ns import qn
from pptx.util import Inches, Pt

HEAD = ["Date", "Time ({tz})", "Temp, 54 ft\n(°F)", "Probability Temp, 54 ft <40°F", "Wind Direction",
        "Sustained wind, 132.5 ft\n(knots)", "Peak wind, 132.5 ft\n(knots)", "Peak wind, 132.5 ft\n>45 knots",
        "Precipitation Probability",
        "Lightning within 20nm Probability", "Hail Probability"]
WIDTH = [1.15, .95, 1.2, 1.1, 1.1, 1.1, 1.05, 1.1, 1.25, 1.25, 1.08]


def _cell(c, text, size, bold, fill, left, white=False):
    c.vertical_anchor = MSO_ANCHOR.MIDDLE
    c.margin_top = c.margin_bottom = Inches(.02)
    c.margin_left, c.margin_right = Inches(.1 if left else .04), Inches(.04)
    tf = c.text_frame
    tf.word_wrap = True
    for k, line in enumerate(text.split("\n")):
        p = tf.paragraphs[0] if k == 0 else tf.add_paragraph()
        p.alignment = PP_ALIGN.LEFT if left else PP_ALIGN.CENTER
        r = p.add_run()
        r.text = line
        r.font.size, r.font.bold = Pt(size), bold
        r.font.color.theme_color = MSO_THEME_COLOR.BACKGROUND_1 if white else MSO_THEME_COLOR.TEXT_1
    c.fill.solid()
    if isinstance(fill, RGBColor):
        c.fill.fore_color.rgb = fill
    else:
        c.fill.fore_color.theme_color = fill
    pr = c._tc.get_or_add_tcPr()
    first = pr[0] if len(pr) else None
    for tag in ("a:lnL", "a:lnR", "a:lnT", "a:lnB"):
        ln = etree.SubElement(pr, qn(tag))
        if tag == "a:lnB":
            ln.set("w", "9525")
            sf = etree.SubElement(ln, qn("a:solidFill"))
            etree.SubElement(sf, qn("a:srgbClr")).set("val", "BFBFBF")
        else:
            ln.set("w", "0")
            etree.SubElement(ln, qn("a:noFill"))
        if first is not None:
            first.addprevious(ln)       # borders come before the fill in the schema


WHITE, GRAY, DARK = MSO_THEME_COLOR.BACKGROUND_1, RGBColor(0xE4, 0xE4, 0xE4), MSO_THEME_COLOR.ACCENT_1


def _slide(prs, header, rows, fills, widths, note, speaker, head_h, row_h, head_size, bold_cols, name):
    s = prs.slides.add_slide(next(x for x in prs.slide_layouts if x.name == "Forecast table"))
    s.placeholders[100].text = note
    shape = s.shapes.add_table(len(rows) + 1, len(header), Inches(.5), Inches(.5), Inches(sum(widths)),
                               Inches(head_h + row_h * len(rows)))
    shape.name = name
    t = shape.table
    tp = t._tbl.tblPr
    tp.set("bandRow", "0")
    sid = tp.find(qn("a:tableStyleId"))
    if sid is not None:
        sid.text = "{2D5ABB26-0587-4C30-8999-92F81FD0307C}"      # no built-in style
    for i, w in enumerate(widths):
        t.columns[i].width = Inches(w)
    t.rows[0].height = Inches(head_h)
    for i, h in enumerate(header):
        _cell(t.cell(0, i), h, head_size, True, DARK, i == 0, white=True)
    for k, r in enumerate(rows):
        t.rows[k + 1].height = Inches(row_h)
        for i, v in enumerate(r):
            _cell(t.cell(k + 1, i), v, 14, i in bold_cols, fills[k], i == 0)
    s.notes_slide.notes_text_frame.text = speaker
    return s


def _sections(prs, groups):
    ids = [x.get("id") for x in prs.slides._sldIdLst]
    p14 = "http://schemas.microsoft.com/office/powerpoint/2010/main"
    root = prs.part._element
    ext_lst = root.find(qn("p:extLst"))
    if ext_lst is None:
        ext_lst = etree.SubElement(root, qn("p:extLst"))
    ext = etree.SubElement(ext_lst, qn("p:ext"))
    ext.set("uri", "{521415D9-36F7-43E2-AB2F-B90AF26B5E84}")
    lst = etree.SubElement(ext, f"{{{p14}}}sectionLst", nsmap={"p14": p14})
    k = 0
    for j, (name, n) in enumerate(groups):
        sec = etree.SubElement(lst, f"{{{p14}}}section")
        sec.set("name", name)
        sec.set("id", f"{{6F9A1B0{j}-39B0-4C3A-9E1D-0A1B2C3D4E5F}}")
        sl = etree.SubElement(sec, f"{{{p14}}}sldIdLst")
        for i in ids[k:k + n]:
            etree.SubElement(sl, f"{{{p14}}}sldId").set("id", i)
        k += n


def _pack(rows, most=14):
    """Days per slide so that no slide has more than `most` rows (late in the evening today's rows are gone)."""
    sizes, used = [], most + 1
    for d in dict.fromkeys(r["row"][0] for r in rows):
        n = sum(r["row"][0] == d for r in rows)
        if used + n > most:
            sizes, used = sizes + [0], 0
        sizes[-1] += 1
        used += n
    return sizes


def _pages(rows, sizes):
    """Split rows into slides by whole days; sizes = days per slide."""
    days = list(dict.fromkeys(r["row"][0] for r in rows))
    out, k = [], 0
    for n in sizes:
        want = set(days[k:k + n])
        page = [r for r in rows if r["row"][0] in want]
        if page:
            out.append(page)
        k += n
    return out


def _verification(prs, tz, check, notes):
    """First slide: yesterday's forecast against the 39B towers, then the main points in words."""
    head = ["Date", f"Time ({tz})", "Temp, 54 ft (°F)\nForecast", "Temp, 54 ft (°F)\nObserved",
            "Sustained wind, 132.5 ft (knots)\nForecast", "Sustained wind, 132.5 ft (knots)\nObserved",
            "Peak wind, 132.5 ft (knots)\nForecast", "Peak wind, 132.5 ft (knots)\nObserved"]
    rows = check["rows"] or [["No verification for yesterday"] + [""] * 7]
    s = _slide(prs, head, rows, [WHITE] * len(rows),        # one day, so no gray
               [1.33, 1.2, 1.6, 1.6, 1.65, 1.65, 1.65, 1.65], notes["check"], notes["speaker"], .95, .45, 13, {0},
               "Verification table")
    if not check["rows"]:
        t = s.shapes[-1].table
        t.cell(1, 0).merge(t.cell(1, 7))
    if check["points"]:
        box = s.shapes.add_textbox(Inches(.5), Inches(.5 + .95 + .45 * len(rows) + .3), Inches(12.33), Inches(2.2))
        box.name = "Verification summary"
        tf = box.text_frame
        tf.word_wrap = True
        tf.margin_left = Inches(.1)
        for k, (lead, text) in enumerate(check["points"]):
            p = tf.paragraphs[0] if k == 0 else tf.add_paragraph()
            p.space_after = Pt(8)
            for v, b in ((lead + ": ", True), (text, False)):
                q = p.add_run()
                q.text = v
                q.font.size, q.font.bold = Pt(16), b
                q.font.color.theme_color = MSO_THEME_COLOR.TEXT_1


def build(path, tz, check, changes, prior_label, six, three, hazard, notes):
    prs = Presentation(Path(__file__).with_name("template.pptx"))
    prs.core_properties.title = "KSC 39B Exposure"
    _verification(prs, tz, check, notes)
    groups = list(dict.fromkeys(c[0] for c in changes))
    rows = changes or [["No significant changes" if prior_label else "No earlier forecast on file", "", "", "", ""]]
    _slide(prs, ["Biggest changes", "Date", f"Time ({tz})", f"Prior ({prior_label})" if prior_label else "Prior", "Now"],
           rows, [GRAY if groups and groups.index(c[0]) % 2 else WHITE for c in rows], [4.33, 2, 2, 2, 2],
           notes["changes"], notes["speaker_changes"], .52, .42, 14, {0, 4}, "Biggest changes table")
    head = [h.format(tz=tz) for h in HEAD]
    counts = [1, 1]
    order = list(dict.fromkeys(r["row"][0] for r in six))
    for rowset, sizes, key, label in ((six, (3, 2, 2), "six", "6-hour forecast table"),
                                      (three, _pack(three), "three", "3-hour forecast table")):
        pages = _pages(rowset, sizes)
        for n_page, page in enumerate(pages):
            fills = [GRAY if order.index(r["row"][0]) % 2 else WHITE for r in page]      # gray and white divide the days
            haz = [f"{d}: {hazard[d]}" for d in dict.fromkeys(r["row"][0] for r in page) if d in hazard]
            note = notes[key] + (" Hazards, " + "; ".join(haz) + "." if haz else "")
            if key == "three" or n_page == 0:       # the range is verified for days 1-3 only
                note += notes.get(f"range_{key}", "")
            if any("*" in r["row"][8] + r["row"][9] for r in page):
                note += notes["star"]
            if any(r["severe"] for r in page):
                note += notes["severe"]
            _slide(prs, head, [r["row"] for r in page], fills, WIDTH, note, notes["speaker"], .75,
                   .37 if len(page) > 12 else .41, 12, {0}, label)
        counts.append(len(pages))
    _sections(prs, list(zip(["Verification", "Biggest changes", "6-hour forecast", "3-hour forecast, days 1-3"], counts)))
    prs.save(path)
