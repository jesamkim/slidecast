import os
import re
import time
from datetime import datetime, timezone

import boto3

from ddb import DeckRepo
import deck_model as dm

_KEY_RE = re.compile(r"^slides/(?P<deck>[^/]+)/v(?P<n>\d+)/index\.html$")


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_key(key: str):
    m = _KEY_RE.match(key)
    if not m:
        raise ValueError(f"unexpected key: {key}")
    return m.group("deck"), int(m.group("n"))


# ---------------------------------------------------------------- 3d-slide decks
# Decks built by the 3d-slide skill are a three.js/WebGL film, not a stack of
# .slide sections: there is no #stage/.slide structure to toggle, the first
# seconds show a loading bar while every scene's shaders compile, and the
# picture lives in a WebGL canvas. The runtime ships a deterministic capture
# API instead: load with `?capture`, wait for `window.__deckReady`, then
# `Deck.seek(scene, beat, secondsIntoBeat)` renders that exact frame
# synchronously. These decks need a software GL (SwiftShader); --disable-gpu
# is kept for html-slide decks, whose path is unchanged.
_3D_SIGNATURES = (b"Deck.scene(", b"__deckReady", b"seekTransition")
_HTML_SLIDE_SIGNATURE = b"fit(); show(cur);"
# A PDF page per beat (end state) reads like a handout of the talk. Past this
# many beats we fall back to one page per scene (end of its last beat), and
# never render more than _3D_MAX_PAGES pages, so a long keynote still fits
# the Lambda timeout and memory.
_3D_MAX_BEAT_PAGES = 40
_3D_MAX_PAGES = 60
# Wall-clock budgets. The Lambda has 300 s for PNG + PDF; once the PDF budget
# is spent the document ends early (pages so far are kept) instead of the
# whole artifact being lost to a timeout.
_3D_READY_TIMEOUT_MS = 45000
_3D_PDF_BUDGET_S = 150
# Seconds kept free before the invocation deadline for PDF assembly, the S3
# put and the metadata update. The deadline comes from the Lambda context.
_3D_ASSEMBLY_RESERVE_S = 40
_deadline = None  # time.monotonic() value, set per invocation by handler()


class Render3DError(RuntimeError):
    """A 3d-slide deck could not be rendered. Raised instead of falling back
    to the generic path for the PDF, which would only capture the runtime's
    'needs WebGL' notice or its loading screen."""


def _time_left() -> float:
    return float("inf") if _deadline is None else _deadline - time.monotonic()
_BASE_ARGS = ["--no-sandbox", "--single-process", "--disk-cache-size=1", "--media-cache-size=1"]
_GL_ARGS = ["--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--ignore-gpu-blocklist"]


def is_3d_deck(html_bytes: bytes) -> bool:
    # The html-slide engine wins: a 2D deck that merely quotes these runtime
    # names in its text must keep its own (unchanged) capture path.
    if _HTML_SLIDE_SIGNATURE in html_bytes:
        return False
    return all(sig in html_bytes for sig in _3D_SIGNATURES)


def _launch_kwargs(gl: bool) -> dict:
    args = list(_BASE_ARGS) + (list(_GL_ARGS) if gl else ["--disable-gpu"])
    kw = {"args": args}
    exe = os.environ.get("CHROMIUM_PATH")
    if exe:
        kw["executable_path"] = exe
    return kw


def _write_temp_html(html_bytes: bytes) -> str:
    import tempfile
    with tempfile.NamedTemporaryFile(suffix=".html", delete=False) as f:
        f.write(html_bytes)
        return f.name


def _open_3d(p, html_path: str):
    """Launch Chromium with software GL and open the deck in capture mode.

    Returns (browser, page, beats) where beats[i] lists scene i's beat durations.
    Raises if the runtime never reports ready (e.g. WebGL unavailable)."""
    browser = p.chromium.launch(headless=True, **_launch_kwargs(gl=True))
    try:
        page = browser.new_page(viewport={"width": 1920, "height": 1080}, device_scale_factor=1)
        # 3d-slide builds are fully inlined (the builder refuses network URLs),
        # so the renderer never needs the network: refuse it, which also keeps
        # untrusted deck JS from reaching anything from inside the Lambda.
        page.route("**/*", lambda route: route.continue_()
                   if route.request.url.startswith(("file:", "data:", "blob:"))
                   else route.abort())
        page.goto(f"file://{html_path}?capture", wait_until="load", timeout=30000)
        page.wait_for_function("() => window.__deckReady === true", timeout=_3D_READY_TIMEOUT_MS)
        try:
            page.evaluate("() => document.fonts && document.fonts.ready")
        except Exception:
            pass
        # When WebGL is unavailable the runtime shows a .d-nogl notice and has
        # no canvas, yet capture mode still reports ready: treat that as a
        # failed render rather than storing the notice as the deck.
        if not page.evaluate(
                "() => !document.querySelector('.d-nogl') && !!document.querySelector('#deck canvas')"):
            raise RuntimeError("3d deck has no WebGL canvas")
        beats = page.evaluate(
            "() => Deck.scenes.map(s => (s.beats || []).map(b => +b.dur || 0))")
        if not beats or not any(beats):
            raise RuntimeError("3d deck reports no scenes/beats")
        return browser, page, beats
    except Exception:
        browser.close()
        raise


def _seek_3d(page, scene: int, beat: int, sec: float) -> None:
    page.evaluate("([i, b, t]) => Deck.seek(i, b, t)", [scene, beat, sec])
    # seek renders synchronously; give the compositor a moment to present the
    # GL frame and the DOM text it just positioned (capture.mjs uses 80 ms).
    page.wait_for_timeout(120)


def _capture_3d_png(html_bytes: bytes) -> bytes:
    """Cover image: the first scene at the end of its last beat (fully built)."""
    from playwright.sync_api import sync_playwright
    html_path = _write_temp_html(html_bytes)
    try:
        with sync_playwright() as p:
            browser, page, beats = _open_3d(p, html_path)
            try:
                last = max(len(beats[0]) - 1, 0)
                _seek_3d(page, 0, last, beats[0][last] if beats[0] else 0)
                return page.screenshot(type="png")
            finally:
                browser.close()
    finally:
        try:
            os.unlink(html_path)
        except OSError:
            pass


def _3d_pdf_plan(beats: list) -> list:
    """(scene, beat, sec) frames for the PDF: every beat's end state, or each
    scene's final frame when the deck has more than _3D_MAX_BEAT_PAGES beats."""
    total = sum(len(b) for b in beats)
    plan = []
    for i, durs in enumerate(beats):
        if not durs:
            continue
        if total <= _3D_MAX_BEAT_PAGES:
            plan.extend((i, b, d) for b, d in enumerate(durs))
        else:
            plan.append((i, len(durs) - 1, durs[-1]))
    if len(plan) > _3D_MAX_PAGES:
        print(f"3d-slide PDF: {len(plan)} pages planned, keeping the first {_3D_MAX_PAGES}")
        plan = plan[:_3D_MAX_PAGES]
    return plan


def _merge_line_runs(texts: list) -> list:
    """3d-slide splits headlines into one span per word (data-split="word"),
    with the spaces as separate whitespace-only text nodes that the shared
    collector drops. Re-join consecutive runs that sit on the same rendered
    line, inserting a space where the visual gap is word-sized, so PDF search
    and copy see "Slidecast WebGL" rather than "SlidecastWebGL"."""
    out = []
    for t in texts:
        prev = out[-1] if out else None
        if prev is not None:
            h = min(prev["h"], t["h"]) or 1.0
            same_line = abs(prev["y"] - t["y"]) < 0.5 * h and abs(prev["h"] - t["h"]) < 0.5 * h
            gap = t["x"] - (prev["x"] + prev["w"])
            size = prev.get("fontSizePx", 16) or 16
            if same_line and -0.1 * size <= gap <= 1.5 * size:
                sep = " " if gap > 0.12 * size else ""
                right = max(prev["x"] + prev["w"], t["x"] + t["w"])
                top = min(prev["y"], t["y"])
                bottom = max(prev["y"] + prev["h"], t["y"] + t["h"])
                prev.update(text=prev["text"] + sep + t["text"], w=right - prev["x"], y=top, h=bottom - top)
                continue
        out.append(dict(t))
    return out


def _assemble_pdf(shots: list, per_page_texts: list, per_page_links: list) -> bytes:
    import io
    from PIL import Image
    images = [Image.open(io.BytesIO(b)).convert("RGB") for b in shots]
    out = io.BytesIO()
    images[0].save(out, format="PDF", save_all=True, append_images=images[1:], resolution=96.0)
    pdf = _overlay_text_layer(out.getvalue(), per_page_texts)
    return _overlay_link_annotations(pdf, per_page_links)


def _capture_3d_pdf(html_bytes: bytes) -> bytes:
    """One screenshot page per planned frame, plus the same invisible text
    layer and link annotations the html-slide path produces. Scene DOM lives
    under .d-stage (1920x1080 design space; hidden scenes are display:none, so
    the shared collector only sees the visible one)."""
    from playwright.sync_api import sync_playwright
    html_path = _write_temp_html(html_bytes)
    try:
        with sync_playwright() as p:
            browser, page, beats = _open_3d(p, html_path)
            shots, texts, links = [], [], []
            t0 = time.monotonic()
            try:
                plan = _3d_pdf_plan(beats)
                for k, (scene, beat, sec) in enumerate(plan):
                    if shots and (time.monotonic() - t0 > _3D_PDF_BUDGET_S
                                  or _time_left() < _3D_ASSEMBLY_RESERVE_S):
                        print(f"3d-slide PDF: time budget reached, stopping at {k}/{len(plan)} pages")
                        break
                    _seek_3d(page, scene, beat, sec)
                    shots.append(page.screenshot(type="png"))
                    collected = page.evaluate(_COLLECT_JS, {"stage": ".d-stage", "root": ".d-stage"})
                    texts.append(_merge_line_runs(collected["texts"]))
                    links.append(collected["links"])
            finally:
                browser.close()
        return _assemble_pdf(shots, texts, links)
    finally:
        try:
            os.unlink(html_path)
        except OSError:
            pass


def _try_3d(fn, html_bytes: bytes):
    """Run a 3d capture; on failure log and return None so the caller falls
    back to the generic path (a thumbnail of whatever the page shows is better
    than no thumbnail)."""
    try:
        return fn(html_bytes)
    except Exception as e:  # noqa: BLE001 - fallback is the point
        print(f"3d-slide capture failed, falling back: {e!r}")
        return None


def capture_png(html_bytes: bytes) -> bytes:
    """Render the deck's first frame to a 1920x1080 PNG using headless Chromium.

    Runs inside a container-image Lambda (see lambdas/thumbnail/Dockerfile).
    Playwright manages its own Chromium install under PLAYWRIGHT_BROWSERS_PATH,
    so we let it pick the executable. The playwright import stays inside this
    function so the module remains importable without playwright (tests stub
    capture_png directly).
    """
    if is_3d_deck(html_bytes):
        png = _try_3d(_capture_3d_png, html_bytes)
        if png is not None:
            return png
    import tempfile
    from playwright.sync_api import sync_playwright

    with tempfile.NamedTemporaryFile(suffix=".html", delete=False) as f:
        f.write(html_bytes)
        html_path = f.name
    # Playwright's launch() creates its own temp user-data-dir and removes it
    # on browser.close(); we just tell Chromium to keep on-disk caches tiny.
    launch_args = [
        "--no-sandbox", "--disable-gpu", "--single-process",
        "--disk-cache-size=1", "--media-cache-size=1",
    ]
    launch_kwargs = {"args": launch_args}
    exe = os.environ.get("CHROMIUM_PATH")
    if exe:
        launch_kwargs["executable_path"] = exe
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, **launch_kwargs)
            try:
                page = browser.new_page(viewport={"width": 1920, "height": 1080})
                page.goto(f"file://{html_path}", wait_until="load", timeout=15000)
                # Give @font-face (bundled Noto CJK, embedded base64) a brief moment to apply.
                # Do NOT wait for networkidle: html-slide decks animate continuously and never
                # reach network idle, which would burn the whole Lambda timeout.
                try:
                    page.evaluate("() => document.fonts && document.fonts.ready")
                except Exception:
                    pass
                # Cover slides run entry transitions up to ~1.4s (accent gradient fade),
                # so a 1s wait can capture a mid-fade frame.
                page.wait_for_timeout(1800)
                png = page.screenshot(type="png")
            finally:
                browser.close()
        return png
    finally:
        try:
            os.unlink(html_path)
        except OSError:
            pass


def _overlay_text_layer(image_pdf: bytes, per_page_texts: list) -> bytes:
    """Merge an invisible text layer onto a flat image PDF.

    `per_page_texts[i]` is a list of {text,x,y,w,h,fontSizePx} in #stage
    pixel space (1920x1080, origin top-left), collected per rendered line
    box via the Range API in capture_pdf (wrapped paragraphs yield one
    entry per line). For each page we draw the same strings
    with reportlab in text render mode 3 (invisible: no fill, no stroke),
    then merge that overlay into the screenshot page with pypdf. The render
    stays pixel-identical while the PDF becomes selectable and searchable.

    Font: reportlab's built-in CID font HYSMyeongJo-Medium covers Hangul
    and ships a ToUnicode CMap, so extraction (copy/search) round-trips
    Korean text. Glyph shapes are irrelevant because nothing is painted.
    Coordinate mapping matches _overlay_link_annotations: sx=pw/1920,
    sy=ph/1080, y flipped to PDF's bottom-left origin.
    """
    import io
    from pypdf import PdfReader, PdfWriter
    from reportlab.pdfgen import canvas
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont

    FONT = "HYSMyeongJo-Medium"
    try:
        pdfmetrics.getFont(FONT)
    except KeyError:
        pdfmetrics.registerFont(UnicodeCIDFont(FONT))

    STAGE_W, STAGE_H = 1920, 1080
    # Clone into the writer first, then merge onto the writer's pages:
    # pypdf deprecates merge_page on reader pages not attached to a writer.
    writer = PdfWriter(clone_from=io.BytesIO(image_pdf))
    for pi, page in enumerate(writer.pages):
        texts = per_page_texts[pi] if pi < len(per_page_texts) else []
        if texts:
            pw = float(page.mediabox.width)
            ph = float(page.mediabox.height)
            sx, sy = pw / STAGE_W, ph / STAGE_H
            buf = io.BytesIO()
            c = canvas.Canvas(buf, pagesize=(pw, ph))
            for tx in texts:
                content = tx.get("text", "")
                if not content:
                    continue
                size = max(float(tx.get("fontSizePx", 16)) * sy, 1.0)
                x = tx["x"] * sx
                # Baseline sits above the box bottom by roughly the font's
                # descent (~0.2em) so a selection highlight lines up with
                # the rendered glyphs. Extraction does not depend on this.
                y = ph - (tx["y"] + tx["h"]) * sy + 0.2 * size
                to = c.beginText(x, y)
                to.setFont(FONT, size)
                to.setTextRenderMode(3)  # invisible
                # Stretch/squeeze the run to the on-screen width so the
                # selectable region tracks the visible text run.
                natural = pdfmetrics.stringWidth(content, FONT, size)
                if natural > 0:
                    scale = tx["w"] * sx / natural * 100.0
                    to.setHorizScale(min(max(scale, 1.0), 1000.0))
                to.textOut(content)
                c.drawText(to)
            c.save()
            overlay = PdfReader(io.BytesIO(buf.getvalue())).pages[0]
            page.merge_page(overlay)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _overlay_link_annotations(image_pdf: bytes, per_page_links: list) -> bytes:
    """Add clickable URI link annotations onto a flat image PDF.

    `per_page_links[i]` is a list of {href,x,y,w,h} in #stage pixel space
    (1920x1080, origin top-left). We map those onto each PDF page's box,
    flipping to PDF's bottom-left origin. This gives the screenshot-assembled
    PDF (which is pixel-identical to the on-screen deck) real clickable links
    without changing a single pixel of the render.
    """
    import io
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import (ArrayObject, FloatObject, NumberObject,
                               DictionaryObject, NameObject, TextStringObject)

    STAGE_W, STAGE_H = 1920, 1080
    reader = PdfReader(io.BytesIO(image_pdf))
    writer = PdfWriter()
    for pi, page in enumerate(reader.pages):
        pw = float(page.mediabox.width)
        ph = float(page.mediabox.height)
        sx, sy = pw / STAGE_W, ph / STAGE_H
        for lk in (per_page_links[pi] if pi < len(per_page_links) else []):
            href = lk.get("href")
            if not isinstance(href, str):
                continue
            # Only external http(s) links become URI annotations. An in-deck
            # fragment link (#s10) resolves against the temporary file:// doc,
            # so emitting it as a URI would point at a deleted /tmp path — skip
            # those rather than create a broken link. (This deck has none.)
            if not href.startswith(("http://", "https://")):
                continue
            x1 = lk["x"] * sx
            x2 = (lk["x"] + lk["w"]) * sx
            y1 = ph - (lk["y"] + lk["h"]) * sy  # flip to PDF origin (bottom-left)
            y2 = ph - lk["y"] * sy
            # FloatObject: a 1920x1080 stage maps to a 1440x810pt page, so
            # coordinates are fractional; NumberObject would int()-truncate
            # them and shift/shrink the hitbox by up to a point.
            annot = DictionaryObject({
                NameObject("/Type"): NameObject("/Annot"),
                NameObject("/Subtype"): NameObject("/Link"),
                NameObject("/Rect"): ArrayObject(
                    [FloatObject(x1), FloatObject(y1), FloatObject(x2), FloatObject(y2)]),
                NameObject("/Border"): ArrayObject(
                    [NumberObject(0), NumberObject(0), NumberObject(0)]),
                NameObject("/A"): DictionaryObject({
                    NameObject("/S"): NameObject("/URI"),
                    NameObject("/URI"): TextStringObject(href),
                }),
            })
            ref = writer._add_object(annot)
            if "/Annots" in page:
                page[NameObject("/Annots")].append(ref)
            else:
                page[NameObject("/Annots")] = ArrayObject([ref])
        writer.add_page(page)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


# Per-page text/link collector, shared by the html-slide and 3d-slide PDF
# paths. `a.stage` is the 1920x1080 design-space element (coordinates are
# reported relative to it); `a.root` scopes which subtree is the current page.
_COLLECT_JS = """(a) => {
    const STAGE_W = 1920, STAGE_H = 1080;
    const st = document.querySelector(a.stage).getBoundingClientRect();
    const slide = document.querySelector(a.root);
    const links = [...document.querySelectorAll(a.root + ' a[href]')]
        .map(el => { const r = el.getBoundingClientRect();
            // SVG <a>: href is an SVGAnimatedString, not a string.
            const href = typeof el.href === 'string' ? el.href
                : ((el.href && el.href.baseVal) || el.getAttribute('href') || '');
            return { href, x: r.left - st.left, y: r.top - st.top,
                     w: r.width, h: r.height }; })
        .filter(o => o.w > 0 && o.h > 0);
    const fullyHidden = el => {
        for (let e = el; e && e.nodeType === 1; e = e.parentElement) {
            const cs = getComputedStyle(e);
            if (cs.display === 'none' || cs.visibility === 'hidden'
                || parseFloat(cs.opacity) === 0) return true;
            // Intersecting arbitrary clip-path shapes exactly is
            // not worth it here: decks only use clip-path to hide
            // content, so any non-none value counts as hidden.
            if (cs.clipPath && cs.clipPath !== 'none') return true;
        }
        return false;
    };
    const unreadableStyle = el => {
        const cs = getComputedStyle(el);
        // color: transparent (any zero-alpha rgba) paints no glyphs.
        const m = cs.color.match(/rgba?\\(([^)]+)\\)/);
        if (m) {
            const parts = m[1].split(',').map(v => parseFloat(v));
            if (parts.length === 4 && parts[3] === 0) return true;
        }
        if (parseFloat(cs.fontSize) === 0) return true;
        // text-indent:-9999px-style hiding. The -1000px cutoff
        // keeps legitimate hanging indents (a few em at most)
        // while catching the offscreen-hiding idiom.
        if (parseFloat(cs.textIndent) <= -1000) return true;
        return false;
    };
    // Visible clip window for an element, in viewport coords:
    // the stage box (0,0,1920,1080 in stage space) intersected
    // with every overflow-clipping ancestor's border box.
    const clipWindow = el => {
        const c = { left: st.left, top: st.top,
                    right: st.left + STAGE_W, bottom: st.top + STAGE_H };
        for (let e = el; e && e.nodeType === 1; e = e.parentElement) {
            const cs = getComputedStyle(e);
            if (cs.overflowX !== 'visible' || cs.overflowY !== 'visible') {
                const r = e.getBoundingClientRect();
                c.left = Math.max(c.left, r.left);
                c.top = Math.max(c.top, r.top);
                c.right = Math.min(c.right, r.right);
                c.bottom = Math.min(c.bottom, r.bottom);
            }
        }
        return c;
    };
    // Keep a line only when at least half its area survives
    // clipping. Partially clipped lines stay whole (we do not
    // split the string at the clip edge); below the 50%
    // threshold the run is mostly hidden content, so we drop
    // it rather than leak it into search. The threshold is a
    // deliberate simplification: fully visible text always
    // passes, fully clipped text never does, and the rare
    // half-cropped line errs toward privacy over recall.
    const visibleAfterClip = (r, c) => {
        const w = Math.min(r.right, c.right) - Math.max(r.left, c.left);
        const h = Math.min(r.bottom, c.bottom) - Math.max(r.top, c.top);
        if (w <= 0 || h <= 0) return false;
        return w * h >= 0.5 * (r.width * r.height);
    };
    // Split a text node into one run per rendered line box.
    // Single-line nodes short-circuit to the whole-node rect
    // (identical to measuring the node in one go). Multi-line
    // nodes are scanned character by character, extending a
    // Range; a jump in the char rect's top marks a line
    // break. One rects call per character keeps this O(n).
    const lineRuns = node => {
        const whole = document.createRange();
        whole.selectNodeContents(node);
        const boxes = whole.getClientRects();
        if (boxes.length === 0) return [];
        if (boxes.length === 1) {
            const r = boxes[0];
            return [{ text: node.textContent.replace(/\\s+/g, ' ').trim(),
                      left: r.left, top: r.top,
                      right: r.right, bottom: r.bottom,
                      width: r.width, height: r.height }];
        }
        const text = node.textContent;
        const range = document.createRange();
        const runs = [];
        let cur = null;
        for (let i = 0; i < text.length; i++) {
            range.setStart(node, i);
            range.setEnd(node, i + 1);
            const rs = range.getClientRects();
            if (!rs.length) continue;  // collapsed whitespace
            const r = rs[0];
            if (r.width <= 0 && r.height <= 0) continue;
            if (cur && Math.abs(r.top - cur.top) < r.height / 2) {
                cur.end = i + 1;
                cur.left = Math.min(cur.left, r.left);
                cur.right = Math.max(cur.right, r.right);
                cur.bottom = Math.max(cur.bottom, r.bottom);
            } else {
                if (cur) runs.push(cur);
                cur = { start: i, end: i + 1, top: r.top, left: r.left,
                        right: r.right, bottom: r.bottom };
            }
        }
        if (cur) runs.push(cur);
        return runs.map(u => ({
            text: text.slice(u.start, u.end).replace(/\\s+/g, ' ').trim(),
            left: u.left, top: u.top, right: u.right, bottom: u.bottom,
            width: u.right - u.left, height: u.bottom - u.top,
        })).filter(u => u.text && u.width > 0 && u.height > 0);
    };
    const texts = [];
    const walker = document.createTreeWalker(slide, NodeFilter.SHOW_TEXT);
    let node;
    while ((node = walker.nextNode())) {
        const raw = node.textContent;
        if (!raw || !raw.trim()) continue;
        const el = node.parentElement;
        if (!el || fullyHidden(el) || unreadableStyle(el)) continue;
        const fontSizePx = parseFloat(getComputedStyle(el).fontSize) || 16;
        const clip = clipWindow(el);
        for (const run of lineRuns(node)) {
            if (!visibleAfterClip(run, clip)) continue;
            texts.push({
                text: run.text,
                x: run.left - st.left, y: run.top - st.top,
                w: run.width, h: run.height,
                fontSizePx,
            });
        }
    }
    return { links, texts };
}"""


def capture_pdf(html_bytes: bytes) -> bytes:
    """Render each slide as an on-screen screenshot, assemble a PDF, then
    overlay an invisible text layer and clickable link annotations.

    The screenshot assembly makes the PDF pixel-identical to the on-screen
    deck (the html-slide engine relies on a CSS `scale()` fit that Chromium's
    print emulation lays out differently, shifting objects and clipping
    nowrap labels — so print-to-PDF is not an option). Screenshots alone
    produce flat pages; we restore clickable source/resource/demo links by
    reading each anchor's rect (in #stage pixel space) and writing matching
    PDF Link annotations via `_overlay_link_annotations`, and we restore
    selectable/searchable text by reading each visible text node's rect the
    same way and merging an invisible (render mode 3) text layer via
    `_overlay_text_layer` — no rendered pixel changes.
    Falls back to Chromium print-to-PDF for decks without the
    html-slide .slide/#stage structure (that path already has real text).
    3d-slide decks take their own path (see _capture_3d_pdf).
    """
    if is_3d_deck(html_bytes):
        if _time_left() < 2 * _3D_ASSEMBLY_RESERVE_S:
            raise Render3DError("not enough time left for a 3d PDF")
        pdf = _try_3d(_capture_3d_pdf, html_bytes)
        if pdf is None:
            raise Render3DError("3d PDF render failed")
        return pdf
    import tempfile, io
    from playwright.sync_api import sync_playwright
    from PIL import Image

    with tempfile.NamedTemporaryFile(suffix=".html", delete=False) as f:
        f.write(html_bytes)
        html_path = f.name
    # Playwright's launch() creates its own temp user-data-dir and removes it
    # on browser.close(); we just tell Chromium to keep on-disk caches tiny.
    launch_args = [
        "--no-sandbox", "--disable-gpu", "--single-process",
        "--disk-cache-size=1", "--media-cache-size=1",
    ]
    launch_kwargs = {"args": launch_args}
    exe = os.environ.get("CHROMIUM_PATH")
    if exe:
        launch_kwargs["executable_path"] = exe
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, **launch_kwargs)
            try:
                # Do NOT emulate prefers-reduced-motion here: decks use partial opacity
                # to carry meaning (dimmed Geo-tier bars, de-emphasised code lines), and
                # their reduce rules force those to opacity:1, so the PDF would no longer
                # match the screen.
                page = browser.new_page(viewport={"width": 1920, "height": 1080}, device_scale_factor=1)
                page.goto(f"file://{html_path}", wait_until="load", timeout=15000)
                try:
                    page.evaluate("() => document.fonts && document.fonts.ready")
                except Exception:
                    pass
                page.wait_for_timeout(1000)

                n = page.evaluate("() => document.querySelectorAll('.slide').length")
                stage = page.query_selector("#stage")
                if not n or stage is None:
                    # Fallback: non-html-slide deck -> print-to-PDF honoring its @page.
                    return page.pdf(print_background=True, prefer_css_page_size=True)

                # Neutralize the on-screen scale transform so #stage is captured 1:1 at 1920x1080.
                # Also hide the progress bar and slide counter: we drive slides by toggling
                # .active directly (not the engine's show()), so those controls would otherwise
                # freeze at "1 / N" on every page. The deck's @media print hides them too.
                page.evaluate("""() => {
                    const st = document.getElementById('stage');
                    if (st) { st.style.transform = 'none'; st.style.margin = '0'; }
                    const vp = document.getElementById('viewport');
                    if (vp) { vp.style.display = 'block'; }
                    ['progress', 'counter'].forEach(id => {
                        const el = document.getElementById(id);
                        if (el) el.style.display = 'none';
                    });
                }""")

                shots = []
                per_page_links = []
                per_page_texts = []
                for i in range(n):
                    page.evaluate("""(idx) => {
                        const slides = [...document.querySelectorAll('.slide')];
                        slides.forEach((s, k) => s.classList.toggle('active', k === idx));
                        // Decks hook entry animations on `.entered` (the engine adds it
                        // after a reflow, because slides are display:none until active).
                        // We toggle .active directly, so without this the .rise/.bar-grow
                        // start states stay at opacity:0 / scaleX(0) and the capture loses
                        // titles, bars and labels.
                        slides[idx].classList.add('entered');
                        slides[idx].querySelectorAll('[data-step]').forEach(el => {
                            el.classList.add('revealed');
                            el.style.opacity = '1';
                            el.style.transform = 'none';
                            el.style.visibility = 'visible';
                        });
                    }""", i)
                    # Wait out the longest entry transition: the densest slides stagger
                    # bar delays to 1.16s on top of a 600ms grow, so they only settle at
                    # ~1.76s. Capturing earlier freezes marks mid-growth. 2000ms keeps a
                    # 32-slide deck near 70s, inside the 120s function timeout.
                    page.wait_for_timeout(2000)
                    st = page.query_selector("#stage")
                    shots.append(st.screenshot(type="png"))
                    # Collect this slide's <a href> rects and visible text
                    # runs relative to #stage (pixel space). Text is gathered
                    # per rendered LINE BOX (Range.getClientRects), not per
                    # node, so wrapped paragraphs keep one entry per line and
                    # selection/copy in the PDF tracks the real glyph rows.
                    # Hidden content must never leak into the searchable
                    # layer: we drop nodes under display:none / visibility:
                    # hidden / opacity:0 / clip-path ancestors, nodes whose
                    # own style makes glyphs unreadable (transparent color,
                    # font-size:0, offscreen text-indent), and line rects
                    # clipped away by overflow ancestors or the stage bounds.
                    collected = page.evaluate(_COLLECT_JS, {"stage": "#stage", "root": ".slide.active"})
                    per_page_links.append(collected["links"])
                    per_page_texts.append(collected["texts"])
            finally:
                browser.close()

        # Assemble PNGs into a single PDF, one 1920x1080 page per slide.
        images = [Image.open(io.BytesIO(b)).convert("RGB") for b in shots]
        out = io.BytesIO()
        images[0].save(out, format="PDF", save_all=True, append_images=images[1:], resolution=96.0)
        # Merge the invisible text layer first (page content), then add
        # clickable link annotations at each anchor's position.
        pdf = _overlay_text_layer(out.getvalue(), per_page_texts)
        return _overlay_link_annotations(pdf, per_page_links)
    finally:
        try:
            os.unlink(html_path)
        except OSError:
            pass


def handler(event, context=None):
    global _deadline
    _deadline = (time.monotonic() + context.get_remaining_time_in_millis() / 1000.0
                 if context is not None else None)
    s3 = boto3.client("s3")
    repo = DeckRepo(os.environ["TABLE_NAME"])
    bucket = os.environ["BUCKET_NAME"]
    for record in event.get("Records", []):
        key = record["s3"]["object"]["key"]
        deck_id, n = parse_key(key)
        html = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
        png = capture_png(html)
        tkey = dm.thumb_key(deck_id, n)
        # API is the owner of deck/version creation; this function only
        # fills per-version fields, atomically. It must NEVER create the
        # deck item: a hard delete can land while we render, and a create
        # fallback would resurrect the deck as a broken gallery entry.
        # Ordering per artifact: put object FIRST, then the conditional
        # metadata update — so metadata never points at an object that
        # failed to write. When the update reports the deck/version gone
        # (hard delete deletes the item, then sweeps prefixes), the
        # just-written object may have landed after the sweep, so we
        # compensate-delete it; the role's DeleteObject is scoped to the
        # derived-artifact prefixes only.
        s3.put_object(
            Bucket=bucket, Key=tkey, Body=png, ContentType="image/png",
            CacheControl="public, max-age=31536000, immutable",
        )
        if not repo.update_version_fields(
            deck_id, n, {"thumbnailKey": tkey, "sizeBytes": len(html)}, now_iso()
        ):
            s3.delete_object(Bucket=bucket, Key=tkey)
            continue

        try:
            pdf = capture_pdf(html)
        except Render3DError as e:
            # Thumbnail is recorded; leave pdfKey unset rather than storing a
            # PDF of the WebGL notice. The viewer simply offers no PDF.
            print(f"skip PDF for {key}: {e}")
            continue
        pkey = dm.pdf_key(deck_id, n)
        s3.put_object(
            Bucket=bucket, Key=pkey, Body=pdf, ContentType="application/pdf",
            CacheControl="public, max-age=31536000, immutable",
        )
        if not repo.update_version_fields(deck_id, n, {"pdfKey": pkey}, now_iso()):
            s3.delete_object(Bucket=bucket, Key=pkey)
