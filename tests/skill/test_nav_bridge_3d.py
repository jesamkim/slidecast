"""slidecast-nav bridge injection for 3d-slide decks (upload path and the
S3 retrofit script), plus guards that the html-slide path is unchanged."""
import importlib.util
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "skill", "slidecast-append"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lambdas", "api"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "shared"))

import slidecast_append as sa

_PATCH_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "scripts", "patch-decks-nav.py")
_spec = importlib.util.spec_from_file_location("patch_decks_nav", _PATCH_PATH)
pdn = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pdn)


# Shape of a 3d-slide build: stage.js inlined (defines __deckReady), scenes
# registered with Deck.scene(...), and a "</body>" inside a script string
# before the real closing tag. The shim is appended after </html>.
DECK_3D = (
    "<!doctype html><html><head><title>t</title></head><body>"
    "<script>(function(){ window.__deckReady = false; "
    "popup.document.write('<p>x</p></body>'); })();</script>"
    "<script>Deck.scene({ id: 'a', beats: [{dur:1},{dur:1}] });</script>"
    "<script>Deck.start();</script>\n"
    "</body></html>"
)

HTML_SLIDE = (
    "<!doctype html><html><body><div id=stage><section class=slide></section></div>"
    "<script>let cur=1;\n      fit(); show(cur);\n</script></body></html>"
)


def _inject(body: str) -> str:
    return sa.ensure_nav_bridge(body.encode("utf-8")).decode("utf-8")


def test_3d_deck_injected_once_at_end():
    out = _inject(DECK_3D)
    assert out.count(sa.NAV_MARKER_3D) == 1
    assert sa.NAV_MARKER not in out  # html-slide shim not used
    assert out == DECK_3D + "<script>" + sa.NAV_SHIM_3D + "</script>\n"
    # second pass is a no-op
    assert _inject(out) == out


def test_3d_deck_body_only_inside_script_string():
    # real </body> omitted; the only "</body>" lives in a JS string. The
    # original script text must survive intact, with the bridge after it.
    script = "<script>(function(){ window.__deckReady = false; popup.document.write('<p>x</p></body>'); })();</script>"
    body = "<html><body>" + script + "<script>Deck.scene({ id: 'a' });</script>"
    out = _inject(body)
    assert out.startswith(body)
    assert script in out
    assert out.index(script) < out.index(sa.NAV_MARKER_3D)
    assert out.count(sa.NAV_MARKER_3D) == 1
    assert pdn.build_patched_3d(body) == out


def test_3d_deck_uppercase_body():
    upper = DECK_3D.replace("</body></html>", "</BODY></HTML>")
    out = _inject(upper)
    assert out == upper + "<script>" + sa.NAV_SHIM_3D + "</script>\n"


def test_shims_have_double_install_guard():
    for shim in (sa.NAV_SHIM_3D, pdn.SHIM_3D):
        assert "if (window.__slidecastNav3d) return; window.__slidecastNav3d = true;" in shim
        assert "typeof D.beat === 'number'" in shim


def test_already_bridged_3d_deck_untouched():
    # natively bridged build (new stage.js) carries "slidecast-nav"
    native = DECK_3D.replace(
        "</body></html>",
        "<script>/* slidecast-nav bridge (3d-slide) */(function(){})();</script></body></html>",
    )
    raw = native.encode("utf-8")
    assert sa.ensure_nav_bridge(raw) is raw


def test_html_slide_path_unchanged():
    out = _inject(HTML_SLIDE)
    expected = HTML_SLIDE.replace(
        sa.NAV_ENGINE_SIGNATURE, sa.NAV_SHIM + "      " + sa.NAV_ENGINE_SIGNATURE, 1
    )
    assert out == expected
    assert sa.NAV_MARKER_3D not in out
    # retrofit script produces the same bytes for html-slide
    assert pdn.build_patched(HTML_SLIDE) == expected


def test_non_deck_html_untouched():
    for body in (
        "<!doctype html><html><body><h1>hello</h1></body></html>",
        # only one of the two 3d-slide signatures
        "<html><body><script>window.__deckReady=true</script></body></html>",
        "<html><body><script>Deck.scene({})</script></body></html>",
    ):
        raw = body.encode("utf-8")
        assert sa.ensure_nav_bridge(raw) is raw
        assert not pdn.is_3d_slide_deck(body)


def test_retrofit_script_matches_upload_path():
    assert pdn.SHIM_3D == sa.NAV_SHIM_3D
    assert pdn.MARKER_3D == sa.NAV_MARKER_3D
    assert pdn.is_3d_slide_deck(DECK_3D)
    assert not pdn.is_3d_slide_deck(HTML_SLIDE)
    assert pdn.build_patched_3d(DECK_3D) == _inject(DECK_3D)
    assert "slidecast-nav" in pdn.SHIM_3D  # existing idempotency check sees it
