"""Tiltboard plugin: .pptx deck preview (V3.0.0RC3).

Thin glue module loaded by app.py's plugin registry (tiltboard/_plugins/tb_*.py).
SUPPORTS declares the extensions this plugin serves; the core only imports this
module lazily when a matching file is previewed (file_preview tier 2 engaged).
python-pptx is imported lazily INSIDE listing() - a wheel-less board degrades to
one honest card line plus a one-shot console warning, same contract the core used
for py7zr/rarfile before the extraction.

listing() returns the same HTML fragment the core's _office_text_listing used to
build for the .pptx branch (finish/cap logic duplicated here verbatim: ODF keeps
the core's finish(), this plugin owns its own copy).
"""
import os
import logging
from html import escape

log = logging.getLogger("tiltboard.pptx")

SUPPORTS = [".pptx"]

ROW_BUDGET = 20      # small-card row cap - mirrors _archive_listing's capped-listing behaviour one-for-one
HARD_CAP   = 3000    # pathological deck guard; applies even in full mode - an honest tail beats a memory blowout

_warned = False      # one-shot "python-pptx missing" console warning per process


def esc(t):
    return escape(str(t))


def finish(blocks, full):
    """shared tail assembly - same capping/honest-tail behaviour as the core's finish()."""
    if not blocks:
        return "no readable content - download below"
    n = len(blocks)
    if n > HARD_CAP:
        blocks = blocks[:HARD_CAP] + ['<div class="offmore">… truncated - full document via download below</div>']
    elif not full and n > ROW_BUDGET:
        blocks = blocks[:ROW_BUDGET] + ['<div class="offmore">… %d more rows</div>' % (n - ROW_BUDGET)]
    return "".join(blocks)


def listing(real, name, full=False):
    """Render a .pptx deck as an HTML fragment. Returns the fragment string, or
    raises only on truly unexpected errors (the core wraps the call anyway)."""
    global _warned
    blocks = []
    try:
        import pptx  # lazy on purpose - a missing wheel must never crash the whole server
    except ImportError:
        if not _warned:
            _warned = True
            log.warning("pptx preview unavailable - python-pptx missing from interpreter; pip install python-pptx (dev) or add collect_all('python-pptx') to tiltboard.spec before exe rebuild")
        return "needs python-pptx - install it or use download below"   # one honest card line, same shape as the archive lib-missing lines
    try:
        prs = pptx.Presentation(real)
    except Exception as e:  # corrupt/truncated deck -> one honest line, same shape every other listing failure takes
        return "unreadable pptx (%s) - download below" % esc(e)
    slides = list(prs.slides)   # len() for the separators; a slide-deck-sized deck is fine in memory (the output cap bounds what ships)
    total = max(len(slides), 1)
    SW, SH = int(prs.slide_width or 12192000), int(prs.slide_height or 6858000)   # EMU slide box; a hand-rolled deck without sldSz falls back to standard 16:9
    AR = "%d/%d" % (SW, SH)      # aspect-ratio accepts the raw integer pair directly - browsers reduce it internally
    AR_TALL = "%d/%d" % (SW, int(SH * 1.5))   # miniature-only probe canvas: same width, slide box +50% taller so clipped entries surface; zoom keeps the authentic ratio

    def run2(t, p):   # pptx-local span variant of run_span: the first declaration is a readable clamped-pt fallback for cqw-less browsers,
        st = ""       # the proportional cqw second one wins in modern ones - cover titles stay proportionally loud at any card width
                      # without the old true-absolute-pt blowout on small cards; family emission mirrors run_span byte-for-byte
        if p.get("f"):      st += "font-family:'%s';" % p["f"].replace("'", "\\'")
        else:               st += "font-family:'Calibri','Segoe UI',sans-serif;"   # unsized-typeface runs inherit PowerPoint's own default family instead of the browser's wider Arial metrics - at miniature scale that difference decides whether a borderline line like 'Table of Contents:' wraps or not
        if p.get("size"):
            sz = p["size"] * (1.5 if not full else 1.0)   # v2.7RC1 gap-comparison probe per his explicit request - miniature fonts +50% proportionally so he can measure whether gaps shrink relative to ink; reverts to plain pass-through on his verdict
            st += "font-size:%gpt;font-size:%gcqw;" % (min(max(sz, 6.0), 32.0), round(sz * 1270000 / SW, 3))   # uniform-scale cqw: rendered px must equal S_pt*12700 EMU * Wpx/SW_emu, so the cqw value is S_pt*1,270,000/SW_emu - the old *4/3*9525 form was 100x too small and collapsed a 70pt cover title to sub-pixel (slide 1 rendered blank)
        if p.get("b"):      st += "font-weight:bold;"
        if p.get("i"):      st += "font-style:italic;"
        if p.get("c"):      st += "color:%s;" % p["c"]      # only ever a validated #hex or bare css colour name, same contract as run_span
        body = esc(t)
        return '<span style="%s">%s</span>' % (st, body) if st else body

    def props_of(run):   # size/b/i/c resolution - theme-based colours set no key so the span inherits slot colour honestly instead of faking a guess
        p = {}
        try:
            sz = run.font.size
            if sz is not None:
                p["size"] = round(sz.pt, 1)
        except Exception: pass
        try:
            if run.font.bold:   p["b"] = True      # explicit False emits nothing - no font-weight:normal noise
            if run.font.italic: p["i"] = True
        except Exception: pass
        try:
            fn = run.font.name     # the run's own a:latin typeface; None when inherited from theme/master -> key stays unset, honestly
            if fn: p["f"] = fn
        except Exception: pass
        try:
            rgb = run.font.color.rgb     # raises for theme-based colour types -> key stays unset, inherited colour stands
            if rgb is not None:
                p["c"] = "#" + str(rgb)   # RGBColor str()s to RRGGBB without the leading hash
        except Exception: pass
        if "size" not in p:              # no explicit run size anywhere on this shape - theme/master inheritance
            p["size"] = 18.0             # standard body point size, the honest approximation; true inherited values would need master txStyles archaeology beyond card-preview scope (unsized runs used to render at slot-base px and blow up every miniature box)
        return p

    def shape_block(sh):   # one absolutely-positioned div per text/table shape - rough on-screen position; missing coords degrade to a plain flow div inside the box
        pos, bg = "", ""
        wrap_none = False
        try:   # bodyPr@wrap="none" boxes (the fixture's slide-7 kit/incident columns) draw each paragraph as ONE unbroken line past their own edge in PowerPoint - a width cap would wrap mid-sentence against the original render, so they carry no width and never clip (their source box is 6.35% wide yet holds full sentences on single lines)
            bpr = sh.text_frame._txBody.find(pptx.oxml.ns.qn("a:bodyPr"))
            if bpr is not None and bpr.get("wrap") == "none": wrap_none = True
        except Exception: pass   # picture shapes raise on .text_frame before it matters - the table branch below never reads this flag
        lh = "1" if not full else "1.25"   # small-card miniature ships tight single leading - at micro scale a 1.25 line-height renders every entry as text-line/void stripes that read as phantom blank lines between consecutive entries; zoom keeps the verified 1.25 untouched
        try:
            L, T, Wd, Ht = sh.left, sh.top, sh.width, sh.height
            if None not in (L, T):
                lp = max(0.0, min(100.0, L * 100.0 / SW))
                tp = max(0.0, min(100.0, T * 100.0 / SH))
                if wrap_none:   # no width cap, no height clip - the line runs as far right as PowerPoint lets it, past its own box edge
                    pos = "position:absolute;left:%g%%;top:%g%%;white-space:nowrap;line-height:%s;" % (lp, tp, lh)
                elif Wd is not None:   # true source coordinates always win - the old <12% flow-demotion dropped narrow boxes into top-left flow where their text mixed over the slide's positioned title box; hairline-narrow ones now widen instead of losing position, and every box with a real height clips its own overflow like PowerPoint does
                    wid = Wd * 100.0 / SW * (1.5 if not full else 1.0)   # v2.7RC1 probe: miniature boxes scale with their +50% font or the formerly one-line text wraps to two - left/top stay put, dense horizontal neighbours may overlap on some slides; accepted for this measurement round per his explicit request
                    wid = min(wid, max(0.5, 100.0 - lp))   # never run past the slide's right edge even when scaled wide
                    if wid < 12.0:           # narrower than ~1/8 of the slide can't hold its text at miniature scale - widen to a readable floor clamped inside the remaining slide space instead of rendering one-word-per-line columns or dropping into flow
                        wid = min(max(wid, 30.0), 100.0 - lp)
                    pos = "position:absolute;left:%g%%;top:%g%%;width:%g%%;line-height:%s;" % (lp, tp, max(0.5, wid), lh)   # inline line-height on the div itself - theme sheets inherited loose body leading through the cascade and rendered every text group double-spaced; an inline declaration beats any sheet rule without exception
                    # small-card boxes deliberately ship WITHOUT a height clip now - source-% clips kept re-hiding entry tails every time fonts grew, and the AR_TALL stretched canvas gives the unclipped absolute box its vertical room instead; content-sized divs end exactly where their last ink line ends
        except Exception: pass
        try:   # solid fills only - theme/image backgrounds raise and degrade to transparent honestly (same contract as run colours)
            rgb = sh.fill.fore_color.rgb
            if rgb is not None: bg += "background:#%s;" % str(rgb)
        except Exception: pass
        body = ""
        has_ink = False   # strut spans of empty paragraphs are markup without visible ink - the skip test must not mistake them for content or every endParaRPr-only textbox would paint an invisible positioned row
        try:
            if getattr(sh, "has_table", False):   # tables keep the trow look inside their positioned box - every cell rides the same run pipeline as text shapes so its font sizes stay miniature-scaled too (bare esc() cells used to render at slot-base px and overflow their absolute boxes into neighbours)
                rowbits = []
                for tr in sh.table.rows:
                    cellfrags = []
                    for c in tr.cells:
                        parbits = []
                        try:
                            for para in c.text_frame.paragraphs:
                                bits = "".join(run2(t.text or "", props_of(t)) for t in para.runs)
                                if bits.strip(): parbits.append(bits)
                        except Exception: pass
                        cellfrags.append("<br>".join(parbits) if parbits else "")
                    cells = [x for x in cellfrags if x]
                    if cells: rowbits.append('<div class="trow">%s</div>' % " | ".join(cells))
                body = "".join(rowbits)
                has_ink = bool(body.strip())
            else:
                def bullet(para):   # a:pPr/a:buChar literal glyph (the Wingdings markers PowerPoint paints left of each slide-7 line, red on the incident one) - buAutoNum/buNone stay out of card-preview scope honestly
                    try:
                        ppr = para._p.find(pptx.oxml.ns.qn("a:pPr"))
                        if ppr is None: return ""
                        ch_el = ppr.find(pptx.oxml.ns.qn("a:buChar"))
                        if ch_el is None or not ch_el.get("char"): return ""
                        fam = ""
                        bf = ppr.find(pptx.oxml.ns.qn("a:buFont"))
                        if bf is not None and bf.get("typeface"): fam = "font-family:'%s';" % bf.get("typeface").replace("'", "\\'")   # buFont typeface like Wingdings rides the marker span so PUA chars render as glyphs, not tofu
                        return '<span style="%s">%s</span> ' % (fam, esc(ch_el.get("char")))
                    except Exception:
                        return ""
                def ppr_spacing(para):   # a:pPr -> (space-before strut html, line-height style string, space-after strut html) - PowerPoint's own spacing model finally rides the card: lnSpc@spcPct is a multiplier of single (val 100000 IS "single", exactly what a numeric CSS line-height expresses), spcPts are absolute pt riding run2's uniform-scale dual declaration; spcBef/spcAft become strut voids sized pct-times-dominant-run-size or raw pts, joined by the same <br> machinery as empty paragraphs so they render identically to an author-placed blank line
                    try: ppr = para._p.find(pptx.oxml.ns.qn("a:pPr"))
                    except Exception:
                        return "", "", ""
                    if ppr is None: return "", "", ""
                    lh, sb, sa = "", "", ""
                    base_sz = 18.0   # pct-measured before/after space scales off the paragraph's dominant run size - PowerPoint measures it against that text's single-line height; an unsized run falls back to the same honest default run2 applies
                    try:
                        for t in para.runs:
                            q = props_of(t)
                            if q.get("size"): base_sz = q["size"]; break
                    except Exception: pass
                    for c in ppr:
                        n = c.tag.split("}")[-1]
                        if n not in ("lnSpc", "spcBef", "spcAft"): continue
                        ch = list(c)
                        if not ch or not ch[0].get("val"): continue
                        try: v = int(ch[0].get("val"))
                        except Exception: continue
                        cn = ch[0].tag.split("}")[-1]
                        if n == "lnSpc":
                            if cn == "spcPct" and 0 < v <= 200000:
                                lh = "line-height:%g;" % (v / 100000.0)   # the numeric multiplier IS PowerPoint's pct-of-single unit; >2x skips honestly instead of blowing out a miniature line box
                            elif cn == "spcPts" and v > 0:
                                pts = v / 100.0
                                lh = "line-height:%gpt;line-height:%gcqw;" % (pts, round(pts * 1270000 / SW, 3))   # exact/at-least pt line heights ride the identical uniform-scale declaration run sizes use
                        else:
                            if cn == "spcPct" and v > 0: sz = base_sz * v / 100000.0
                            elif cn == "spcPts" and v > 0: sz = v / 100.0
                            else: continue
                            sp = run2("\u200b", {"size": sz})
                            if n == "spcBef": sb += sp
                            else: sa += sp   # both land as parbits entries around the paragraph text - one void per rule, never stacked fabrications
                    return sb, lh, sa
                def rpr_bits(c):   # <a:rPr> attribute resolution mirrored from props_of - sz counts hundredths of a point, b/i only on explicit 1/true, latin typeface + srgbClr colour read off the raw children so sibling line-break elements can never interfere
                    p = {}
                    if c.get("sz"): p["size"] = int(c.get("sz")) / 100.0
                    if c.get("b") in ("1", "true"): p["b"] = True
                    if c.get("i") in ("1", "true"): p["i"] = True
                    for cc in c:   # a:rPr children of interest - theme-based colour types leave the key unset, same honest contract as props_of
                        n2 = cc.tag.split("}")[-1]
                        if n2 == "latin" and cc.get("typeface"): p["f"] = cc.get("typeface")
                        elif n2 == "solidFill":
                            for ccc in cc:
                                if ccc.tag.split("}")[-1] == "srgbClr" and ccc.get("val"): p["c"] = "#" + ccc.get("val")
                    return p

                def para_bits(para):   # ordered child walk of the raw a:p element - python-pptx's .runs silently drops the <a:br/> line-break elements that sit BETWEEN runs (the fixture's slide-5 right box is ONE paragraph whose four visual lines exist purely from three a:brs; a run-only join glues them into one unbroken line that then clips mid-word at the slide edge), so document order comes straight off the XML
                    bits = []
                    for c in para._p:
                        n = c.tag.split("}")[-1]
                        if n == "r":   # a:r children: rPr and t in any schema-legal order
                            text, p = "", {}
                            for cc in c:
                                m = cc.tag.split("}")[-1]
                                if m == "t": text = cc.text or ""
                                elif m == "rPr": p = rpr_bits(cc)
                            if "size" not in p: p["size"] = 18.0   # the same honest inheritance approximation props_of applies to unsized runs - true theme values would need master txStyles archaeology beyond card-preview scope
                            bits.append(run2(text, p))
                        elif n == "br": bits.append("<br>")   # a hard line break exactly where PowerPoint draws one; endParaRPr/fld/pPr fall through unread honestly like the old .runs pass did
                    return "".join(bits)

                parbits = []
                for para in sh.text_frame.paragraphs:   # every source paragraph maps 1:1 to its rendered line(s) - PowerPoint draws an endParaRPr-only (or whitespace-only) paragraph as a real blank line, so the gap stays exactly where the author put it (slide-1 header->items, slide-3 block separation); internal a:br breaks stay inside that one entry, consecutive empty paragraphs stack into that many lines like the original render
                    plain = "".join(r.text for r in para.runs).strip()
                    if plain:
                        has_ink = True
                        sb, lhstyle, sa = ppr_spacing(para)   # author-set spacing finally rides each paragraph's own markup - the fixture proves decks carry lnSpc/spcBef/spcAft that PowerPoint honors and we used to ignore wholesale (slide-2 90% single, slide-3 explicit Single+zero before/after)
                        frag = bullet(para) + para_bits(para)
                        if lhstyle: frag = '<span style="%s">%s</span>' % (lhstyle, frag)   # one inline span wraps exactly this paragraph's content - the <br>-joined flow computes that line box from the declaration inside it
                        if sb: parbits.append(sb)   # space-before strut joins through the same break machinery as empty paragraphs - one author-sized void, nothing fabricated
                        parbits.append(frag)
                        if sa: parbits.append(sa)
                    else:   # blank paragraph = real gap line restored per his explicit ask after the drop experiment - miniature caps at the unsized-run default so ONE source paragraph reads as exactly one line on the card, zoom keeps true author endParaRPr sizes
                        ep_sz = None
                        for c2 in para._p:
                            if c2.tag.split("}")[-1] == "endParaRPr" and c2.get("sz"): ep_sz = int(c2.get("sz")) / 100.0
                        strut_sz = min(ep_sz, 18.0) if (not full and ep_sz) else (ep_sz or 18.0)
                        parbits.append(run2("\u200b", {"size": strut_sz}))   # zero-width space gives the empty span real inline content so its cqw-sized line box actually renders in every browser - a bare empty span produces no boxes at all and would collapse the gap to slot-base px again
                body = "<br>".join(parbits)   # no collapse here any more - a doubled break is intentional spacing from consecutive empty paragraphs
        except Exception:                         # picture / chart / connector shapes raise on .text_frame - nothing to read there, skip honestly like before
            return None
        if not has_ink: return None               # inkless shapes (all-empty-paragraph textboxes, empty tables) contribute nothing to the slide box - struts alone don't count
        style = pos + bg or ("line-height:%s" % lh)   # flow-fallback shapes get the same explicit single-lead inline - they carry no position string to ride on
        return '<div style="%s">%s</div>' % (style, body)

    def walk(shapes):   # GroupShape exposes .shapes - recursing keeps grouped text visible like ungrouped; a group's own offset is ignored (rough position covers it)
        out = []
        for sh in shapes:
            sub = getattr(sh, "shapes", None)
            if sub is not None:
                out.extend(walk(sub))
                continue
            b = shape_block(sh)
            if b is not None:
                out.append(b)
        return out

    sblocks = []   # one complete slide markup string each; BOTH views are the same proportional canvas miniature, so small/big geometry matches line-for-line
    for n, slide in enumerate(slides, 1):
        if len(sblocks) >= HARD_CAP: break   # cheap insurance against a monster deck - the tail slice below still applies
        bgc = ""
        try:   # solid slide backgrounds carry through (dark decks); theme/image backgrounds skip honestly
            rgb = slide.background.fill.fore_color.rgb
            if rgb is not None: bgc += "background:#%s;" % str(rgb)
        except Exception: pass
        parts = []
        try:
            parts = walk(slide.shapes)
        except Exception as e:              # one unreadable slide must not kill the rest of the deck listing
            sblocks.append('<div><div class="tx">%s</div></div>' % esc("slide unreadable (%s)" % e))
            continue
        sblocks.append('<div><div class="offsep">Slide %d of %d</div>' % (n, total)
                       + '<div class="sldbox" style="%sposition:relative;width:100%%;aspect-ratio:%s;container-type:inline-size;">%s</div></div>'
                       % (bgc, AR if full else AR_TALL, "".join(parts)))   # miniature canvas renders 50% TALLER than the true slide ratio - his explicit request for this probe: same width, same fonts, more vertical room so clipped entries surface; zoom keeps the authentic aspect
    if sblocks:
        if full:   # zoom ships every slide unclipped - HARD_CAP in finish() guards monster decks
            blocks.extend(sblocks)
        else:      # small card = first slide only + honest count tail (his "(1st slide only)" contract). He rejected the MEGA flow-text experiment: the miniature look IS the wanted aesthetic, and with blank paragraphs now ZWSP-strut spans at their true endParaRPr size via cqw (instead of fixed slot-base px voids), source-intended gaps stay faithful AND total content falls below each shape box's height:% clip - so the previously missing micro lines fit back in without inflating anything
            blocks.append(sblocks[0])
            if len(sblocks) > 1: blocks.append('<div class="offmore">… %d more slides - double-click for the full deck</div>' % (len(sblocks) - 1))

    return finish(blocks, full)   # was the core's finish() closure; the plugin owns its copy with the same cap/tail contract
