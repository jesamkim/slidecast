"""3d-slide (three.js/WebGL) decks take their own capture path in the
thumbnail Lambda. These tests cover detection, the PDF page plan and the
fallback contract without launching a browser."""
import importlib.util
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lambdas", "api"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "shared"))


def _load():
    path = os.path.join(os.path.dirname(__file__), "..", "..", "lambdas", "thumbnail", "handler.py")
    spec = importlib.util.spec_from_file_location("thumbnail_handler_3d", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


DECK_3D = (b"<!doctype html><html><body><div id='deck'></div><script>"
           b"window.Deck={seekTransition(){}};Deck.scene({id:'a',beats:[{dur:1}]});window.__deckReady=true;"
           b"</script></body></html>")
DECK_HTML_SLIDE = (b"<html><body><div id='stage'><section class='slide'></section></div>"
                   b"<script>fit(); show(cur);</script></body></html>")


def test_detects_3d_deck():
    t = _load()
    assert t.is_3d_deck(DECK_3D)
    assert not t.is_3d_deck(DECK_HTML_SLIDE)
    # Both signatures are required: a page that merely mentions one is not a deck.
    assert not t.is_3d_deck(b"<html>Deck.scene( only</html>")
    assert not t.is_3d_deck(b"<html>__deckReady only</html>")
    # An html-slide deck that quotes the 3d runtime names stays on its own path.
    assert not t.is_3d_deck(DECK_HTML_SLIDE + b"<!-- Deck.scene( __deckReady seekTransition -->")


def test_launch_args_gl_only_for_3d():
    t = _load()
    gl = t._launch_kwargs(gl=True)["args"]
    legacy = t._launch_kwargs(gl=False)["args"]
    assert "--use-angle=swiftshader" in gl and "--enable-unsafe-swiftshader" in gl
    assert "--disable-gpu" not in gl
    # html-slide decks keep the exact flags they were captured with before.
    assert legacy == ["--no-sandbox", "--single-process", "--disk-cache-size=1",
                      "--media-cache-size=1", "--disable-gpu"]


def test_pdf_plan_one_page_per_beat_end_state():
    t = _load()
    plan = t._3d_pdf_plan([[4.5, 8], [], [2, 3, 1]])
    assert plan == [(0, 0, 4.5), (0, 1, 8), (2, 0, 2), (2, 1, 3), (2, 2, 1)]


def test_pdf_plan_falls_back_to_scene_finals_for_long_decks():
    t = _load()
    beats = [[1.0] * 5 for _ in range(10)]  # 50 beats > _3D_MAX_BEAT_PAGES
    assert sum(len(b) for b in beats) > t._3D_MAX_BEAT_PAGES
    plan = t._3d_pdf_plan(beats)
    assert plan == [(i, 4, 1.0) for i in range(10)]


def test_capture_falls_back_when_3d_path_fails(monkeypatch):
    t = _load()

    def boom(_html):
        raise RuntimeError("no webgl")

    monkeypatch.setattr(t, "_capture_3d_png", boom)
    assert t._try_3d(t._capture_3d_png, DECK_3D) is None


def test_capture_png_uses_3d_path(monkeypatch):
    t = _load()
    monkeypatch.setattr(t, "_capture_3d_png", lambda html: b"PNG3D")
    assert t.capture_png(DECK_3D) == b"PNG3D"


def test_capture_pdf_uses_3d_path(monkeypatch):
    t = _load()
    monkeypatch.setattr(t, "_capture_3d_pdf", lambda html: b"PDF3D")
    assert t.capture_pdf(DECK_3D) == b"PDF3D"


def test_collector_is_parameterised_for_both_deck_types():
    t = _load()
    js = t._COLLECT_JS
    assert js.startswith("(a) => {")
    assert "document.querySelector(a.stage)" in js
    assert "document.querySelector(a.root)" in js
    assert "a.root + ' a[href]'" in js
    # The html-slide-specific selectors no longer live inside the shared script.
    assert "getElementById('stage')" not in js and ".slide.active" not in js


def test_pdf_plan_caps_total_pages():
    t = _load()
    beats = [[1.0] for _ in range(t._3D_MAX_PAGES + 25)]
    plan = t._3d_pdf_plan(beats)
    assert len(plan) == t._3D_MAX_PAGES
    assert plan[0] == (0, 0, 1.0) and plan[-1] == (t._3D_MAX_PAGES - 1, 0, 1.0)


def _run(text, x, w, y=100.0, h=40.0, size=40.0):
    return {"text": text, "x": x, "y": y, "w": w, "h": h, "fontSizePx": size}


def test_merge_line_runs_restores_word_spaces():
    t = _load()
    # Word spans "Slidecast" + "WebGL" with a ~0.25em gap, then a new line.
    runs = [_run("Slidecast", 100, 200), _run("WebGL", 310, 120), _run("next", 100, 80, y=160)]
    merged = t._merge_line_runs(runs)
    assert [m["text"] for m in merged] == ["Slidecast WebGL", "next"]
    assert merged[0]["x"] == 100 and merged[0]["w"] == 330


def test_merge_line_runs_joins_touching_glyph_runs_without_space():
    t = _load()
    merged = t._merge_line_runs([_run("Web", 100, 90), _run("GL", 191, 60)])
    assert [m["text"] for m in merged] == ["WebGL"]


def test_merge_line_runs_keeps_far_apart_labels_separate():
    t = _load()
    merged = t._merge_line_runs([_run("x10", 100, 60, size=16, h=18), _run("x100", 900, 70, size=16, h=18)])
    assert [m["text"] for m in merged] == ["x10", "x100"]


def test_link_overlay_skips_non_string_href():
    t = _load()
    pytest = __import__("pytest")
    pytest.importorskip("pypdf")
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (1920, 1080), "white").save(buf, format="PDF", resolution=96.0)
    links = [[{"href": {}, "x": 0, "y": 0, "w": 10, "h": 10},
              {"href": "https://example.com/", "x": 10, "y": 10, "w": 100, "h": 20}]]
    out = t._overlay_link_annotations(buf.getvalue(), links)
    from pypdf import PdfReader
    annots = PdfReader(io.BytesIO(out)).pages[0].get("/Annots") or []
    assert len(annots) == 1


def test_collector_normalises_svg_href():
    t = _load()
    assert "el.href.baseVal" in t._COLLECT_JS


def test_capture_pdf_does_not_fall_back_for_3d(monkeypatch):
    t = _load()
    import pytest

    def boom(_html):
        raise RuntimeError("no webgl")

    monkeypatch.setattr(t, "_capture_3d_pdf", boom)
    with pytest.raises(t.Render3DError):
        t.capture_pdf(DECK_3D)


def test_capture_pdf_refuses_when_deadline_is_near(monkeypatch):
    t = _load()
    import pytest
    called = []
    monkeypatch.setattr(t, "_capture_3d_pdf", lambda h: called.append(1) or b"PDF")
    monkeypatch.setattr(t, "_deadline", t.time.monotonic() + 10)
    with pytest.raises(t.Render3DError):
        t.capture_pdf(DECK_3D)
    assert not called
