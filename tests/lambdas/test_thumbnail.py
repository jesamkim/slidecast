import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lambdas", "thumbnail"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lambdas", "api"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "shared"))
import importlib.util
import boto3
import pytest
from moto import mock_aws

TABLE = "SlideDecks"
BUCKET = "slidecast-test"


def _load_thumbnail_handler():
    path = os.path.join(os.path.dirname(__file__), "..", "..", "lambdas", "thumbnail", "handler.py")
    spec = importlib.util.spec_from_file_location("thumbnail_handler", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_parse_key():
    t = _load_thumbnail_handler()
    assert t.parse_key("slides/roadmap/v3/index.html") == ("roadmap", 3)
    with pytest.raises(ValueError):
        t.parse_key("slides/bad/index.html")


@mock_aws
def test_handler_appends_version(monkeypatch):
    res = boto3.resource("dynamodb", region_name="us-east-1")
    s3 = boto3.client("s3", region_name="us-east-1")
    res.create_table(
        TableName=TABLE,
        AttributeDefinitions=[
            {"AttributeName": "deckId", "AttributeType": "S"},
            {"AttributeName": "status", "AttributeType": "S"},
            {"AttributeName": "updatedAt", "AttributeType": "S"},
        ],
        KeySchema=[{"AttributeName": "deckId", "KeyType": "HASH"}],
        GlobalSecondaryIndexes=[{
            "IndexName": "byUpdatedAt",
            "KeySchema": [
                {"AttributeName": "status", "KeyType": "HASH"},
                {"AttributeName": "updatedAt", "KeyType": "RANGE"},
            ],
            "Projection": {"ProjectionType": "ALL"},
        }],
        BillingMode="PAY_PER_REQUEST",
    )
    s3.create_bucket(Bucket=BUCKET)
    s3.put_object(Bucket=BUCKET, Key="slides/roadmap/v1/index.html", Body=b"<html>deck</html>")
    monkeypatch.setenv("TABLE_NAME", TABLE)
    monkeypatch.setenv("BUCKET_NAME", BUCKET)
    t = _load_thumbnail_handler()
    monkeypatch.setattr(t, "capture_png", lambda html: b"\x89PNG_fake")
    from ddb import DeckRepo
    from deck_model import new_deck_item
    repo = DeckRepo(TABLE, res)
    repo.put(new_deck_item("roadmap", "Roadmap", [], "t0"))
    event = {"Records": [{"s3": {"bucket": {"name": BUCKET}, "object": {"key": "slides/roadmap/v1/index.html"}}}]}
    t.handler(event)
    # New contract (2026-08-01): the API pre-creates the pending version
    # before issuing the upload URL, so a missing version means the deck
    # is being deleted or the event is stale. The handler must NOT invent
    # a version (that was the deck-resurrection path) — it skips.
    item = repo.get("roadmap")
    assert item["currentVersion"] == 0
    assert item["versions"] == []
    # put-then-gate with compensation: the failed gate deletes the PNG
    keys = [o["Key"] for o in s3.list_objects_v2(Bucket=BUCKET).get("Contents", [])]
    assert not any(k.startswith(("thumbnails/", "pdfs/")) for k in keys)


@mock_aws
def test_handler_fills_pending_version_thumbnail(monkeypatch):
    """When the API has already recorded a pending version (thumbnailKey=None),
    the thumbnail Lambda fills the existing record rather than creating a new
    one (which would clobber createdAt)."""
    res = boto3.resource("dynamodb", region_name="us-east-1")
    s3 = boto3.client("s3", region_name="us-east-1")
    res.create_table(
        TableName=TABLE,
        AttributeDefinitions=[
            {"AttributeName": "deckId", "AttributeType": "S"},
            {"AttributeName": "status", "AttributeType": "S"},
            {"AttributeName": "updatedAt", "AttributeType": "S"},
        ],
        KeySchema=[{"AttributeName": "deckId", "KeyType": "HASH"}],
        GlobalSecondaryIndexes=[{
            "IndexName": "byUpdatedAt",
            "KeySchema": [
                {"AttributeName": "status", "KeyType": "HASH"},
                {"AttributeName": "updatedAt", "KeyType": "RANGE"},
            ],
            "Projection": {"ProjectionType": "ALL"},
        }],
        BillingMode="PAY_PER_REQUEST",
    )
    s3.create_bucket(Bucket=BUCKET)
    s3.put_object(Bucket=BUCKET, Key="slides/beta/v1/index.html", Body=b"<html>b</html>")
    monkeypatch.setenv("TABLE_NAME", TABLE)
    monkeypatch.setenv("BUCKET_NAME", BUCKET)
    t = _load_thumbnail_handler()
    monkeypatch.setattr(t, "capture_png", lambda html: b"\x89PNG")
    # Stub the PDF render too, or the handler launches a real browser.
    monkeypatch.setattr(t, "capture_pdf", lambda html: b"%PDF-stub")
    from ddb import DeckRepo
    from deck_model import new_deck_item, add_pending_version
    repo = DeckRepo(TABLE, res)
    # Simulate what the API POST now writes: a pending version.
    item = add_pending_version(new_deck_item("beta", "Beta", [], "t0"), 1, "t1")
    repo.put(item)
    event = {"Records": [{"s3": {"bucket": {"name": BUCKET}, "object": {"key": "slides/beta/v1/index.html"}}}]}
    t.handler(event)
    got = repo.get("beta")
    v1 = next(v for v in got["versions"] if v["n"] == 1)
    assert v1["thumbnailKey"] == "thumbnails/beta/v1.png"
    assert v1["sizeBytes"] == len(b"<html>b</html>")
    assert v1["createdAt"] == "t1"  # preserved from pending record


@mock_aws
def test_handler_respects_parsed_version_out_of_order(monkeypatch):
    res = boto3.resource("dynamodb", region_name="us-east-1")
    s3 = boto3.client("s3", region_name="us-east-1")
    res.create_table(
        TableName=TABLE,
        AttributeDefinitions=[
            {"AttributeName": "deckId", "AttributeType": "S"},
            {"AttributeName": "status", "AttributeType": "S"},
            {"AttributeName": "updatedAt", "AttributeType": "S"},
        ],
        KeySchema=[{"AttributeName": "deckId", "KeyType": "HASH"}],
        GlobalSecondaryIndexes=[{
            "IndexName": "byUpdatedAt",
            "KeySchema": [
                {"AttributeName": "status", "KeyType": "HASH"},
                {"AttributeName": "updatedAt", "KeyType": "RANGE"},
            ],
            "Projection": {"ProjectionType": "ALL"},
        }],
        BillingMode="PAY_PER_REQUEST",
    )
    s3.create_bucket(Bucket=BUCKET)
    s3.put_object(Bucket=BUCKET, Key="slides/roadmap/v3/index.html", Body=b"<html>v3</html>")
    monkeypatch.setenv("TABLE_NAME", TABLE)
    monkeypatch.setenv("BUCKET_NAME", BUCKET)
    t = _load_thumbnail_handler()
    monkeypatch.setattr(t, "capture_png", lambda html: b"\x89PNG_fake")
    from ddb import DeckRepo
    from deck_model import new_deck_item, add_version
    repo = DeckRepo(TABLE, res)
    # deck already at currentVersion=1; a v3 event arrives but the API
    # never recorded a pending v3 (stale/replayed event). New contract:
    # the handler must not mint versions or bump currentVersion.
    item = add_version(new_deck_item("roadmap", "Roadmap", [], "t0"), "thumbnails/roadmap/v1.png", 10, "t1")
    repo.put(item)
    event = {"Records": [{"s3": {"bucket": {"name": BUCKET}, "object": {"key": "slides/roadmap/v3/index.html"}}}]}
    t.handler(event)
    got = repo.get("roadmap")
    assert got["currentVersion"] == 1
    assert [v["n"] for v in got["versions"]] == [1]


# --- capture_pdf text layer (requires local playwright chromium) ---------

_DECK_HTML = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><style>
  html, body { margin: 0; background: #000; }
  #viewport { width: 1920px; height: 1080px; }
  #stage { width: 1920px; height: 1080px; position: relative; background: #111; }
  .slide { display: none; position: absolute; inset: 0; color: #fff;
           font-family: sans-serif; }
  .slide.active { display: block; }
</style></head><body>
<div id="viewport"><div id="stage">
  <div class="slide">
    <h1 style="position:absolute;left:200px;top:150px;font-size:64px">Slidecast 성능 보고서</h1>
    <p style="position:absolute;left:200px;top:400px;font-size:32px">selectable text layer</p>
    <span style="position:absolute;left:200px;top:560px;font-size:32px;visibility:hidden">HIDDENTOKEN</span>
    <a href="https://example.com/doc" style="position:absolute;left:200px;top:700px;font-size:28px;color:#8cf">source link</a>
  </div>
  <div class="slide">
    <p style="position:absolute;left:300px;top:300px;font-size:40px">두 번째 슬라이드</p>
  </div>
</div></div>
</body></html>"""


def _chromium_available():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return False
    try:
        with sync_playwright() as p:
            path = p.chromium.executable_path
        return bool(path) and os.path.exists(path)
    except Exception:
        return False


def test_capture_pdf_has_selectable_text_and_keeps_links():
    """Real-render test: capture_pdf must overlay an invisible text layer so
    the screenshot-assembled PDF is searchable (including Korean), without
    changing the page count or dropping the link annotations."""
    pytest.importorskip("reportlab")
    pdfium = pytest.importorskip("pypdfium2")
    if not _chromium_available():
        pytest.skip("playwright chromium not installed")

    t = _load_thumbnail_handler()
    pdf_bytes = t.capture_pdf(_DECK_HTML.encode("utf-8"))

    doc = pdfium.PdfDocument(pdf_bytes)
    assert len(doc) == 2  # page count unchanged by the overlay

    page0 = doc[0].get_textpage().get_text_bounded()
    assert "Slidecast 성능 보고서" in page0
    assert "selectable text layer" in page0
    assert "HIDDENTOKEN" not in page0  # hidden ancestors are excluded
    page1 = doc[1].get_textpage().get_text_bounded()
    assert "두 번째 슬라이드" in page1

    # Link annotations survive the text-layer merge.
    from pypdf import PdfReader
    import io
    reader = PdfReader(io.BytesIO(pdf_bytes))
    annots = reader.pages[0].get("/Annots") or []
    uris = [a.get_object()["/A"]["/URI"] for a in annots
            if a.get_object().get("/Subtype") == "/Link"]
    assert "https://example.com/doc" in uris


def test_overlay_text_layer_positions_and_unicode():
    """Unit test (no browser): the overlay maps stage coordinates onto the
    page box and round-trips Korean text through the CID font's ToUnicode
    map, while leaving pages without text untouched."""
    pytest.importorskip("reportlab")
    pdfium = pytest.importorskip("pypdfium2")
    import io
    from PIL import Image

    t = _load_thumbnail_handler()
    # Two blank 1920x1080 image pages, like the screenshot assembly makes.
    imgs = [Image.new("RGB", (1920, 1080), (20, 20, 20)) for _ in range(2)]
    buf = io.BytesIO()
    imgs[0].save(buf, format="PDF", save_all=True, append_images=imgs[1:], resolution=96.0)

    texts = [[{"text": "안녕하세요 Slidecast", "x": 100, "y": 200, "w": 600,
               "h": 60, "fontSizePx": 48}], []]
    out = t._overlay_text_layer(buf.getvalue(), texts)

    doc = pdfium.PdfDocument(out)
    assert len(doc) == 2
    assert "안녕하세요 Slidecast" in doc[0].get_textpage().get_text_bounded()
    assert doc[1].get_textpage().get_text_bounded() == ""


_HIDDEN_DECK_HTML = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><style>
  html, body { margin: 0; background: #000; }
  #viewport { width: 1920px; height: 1080px; }
  #stage { width: 1920px; height: 1080px; position: relative; background: #111; }
  .slide { display: none; position: absolute; inset: 0; color: #fff;
           font-family: sans-serif; font-size: 32px; }
  .slide.active { display: block; }
</style></head><body>
<div id="viewport"><div id="stage">
  <div class="slide">
    <p style="position:absolute;left:200px;top:100px">VISIBLEANCHOR text</p>
    <div style="position:absolute;left:200px;top:200px;width:0;height:0;overflow:hidden">
      <span>OVERFLOWTOKEN</span></div>
    <span style="position:absolute;left:200px;top:300px;clip-path:inset(100%)">CLIPPATHTOKEN</span>
    <span style="position:absolute;left:200px;top:400px;color:transparent">TRANSPTOKEN</span>
    <span style="position:absolute;left:-5000px;top:500px">OFFSTAGETOKEN</span>
    <span style="position:absolute;left:200px;top:600px;font-size:0">FONTZEROTOKEN</span>
    <span style="position:absolute;left:200px;top:700px;display:block;width:300px;
                 overflow:hidden;text-indent:-9999px">INDENTTOKEN</span>
  </div>
</div></div>
</body></html>"""


def test_capture_pdf_excludes_hidden_text_variants():
    """Regression for the hidden-text leak: speaker notes and other content
    concealed via overflow:hidden clipping, clip-path, transparent color,
    off-stage positioning, font-size:0 or offscreen text-indent must not
    surface in the PDF's searchable text layer."""
    pytest.importorskip("reportlab")
    pdfium = pytest.importorskip("pypdfium2")
    if not _chromium_available():
        pytest.skip("playwright chromium not installed")

    t = _load_thumbnail_handler()
    pdf_bytes = t.capture_pdf(_HIDDEN_DECK_HTML.encode("utf-8"))

    doc = pdfium.PdfDocument(pdf_bytes)
    text = doc[0].get_textpage().get_text_bounded()
    assert "VISIBLEANCHOR" in text  # sanity: extraction itself still works
    for token in ("OVERFLOWTOKEN", "CLIPPATHTOKEN", "TRANSPTOKEN",
                  "OFFSTAGETOKEN", "FONTZEROTOKEN", "INDENTTOKEN"):
        assert token not in text, f"hidden text leaked: {token}"


_WRAP_DECK_HTML = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><style>
  html, body { margin: 0; background: #000; }
  #viewport { width: 1920px; height: 1080px; }
  #stage { width: 1920px; height: 1080px; position: relative; background: #111; }
  .slide { display: none; position: absolute; inset: 0; color: #fff;
           font-family: sans-serif; }
  .slide.active { display: block; }
</style></head><body>
<div id="viewport"><div id="stage">
  <div class="slide">
    <p id="para" style="position:absolute;left:200px;top:200px;width:340px;
       font-size:32px;line-height:1.4">alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima</p>
  </div>
</div></div>
</body></html>"""


def _measure_screen_line_count(html: str) -> int:
    """Count the paragraph's rendered line boxes in the same Chromium that
    capture_pdf uses (Range.getClientRects gives one rect per line box)."""
    import tempfile
    from playwright.sync_api import sync_playwright

    with tempfile.NamedTemporaryFile(suffix=".html", delete=False, mode="w",
                                     encoding="utf-8") as f:
        f.write(html)
        path = f.name
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
            try:
                page = browser.new_page(viewport={"width": 1920, "height": 1080},
                                        device_scale_factor=1)
                page.goto(f"file://{path}", wait_until="load")
                return page.evaluate("""() => {
                    document.querySelector('.slide').classList.add('active');
                    const node = document.getElementById('para').firstChild;
                    const r = document.createRange();
                    r.selectNodeContents(node);
                    return [...r.getClientRects()].filter(b => b.width > 0).length;
                }""")
            finally:
                browser.close()
    finally:
        os.unlink(path)


def test_capture_pdf_multiline_wrap_keeps_per_line_coordinates():
    """Regression for the multi-line coordinate loss: a wrapped paragraph
    must yield one text run per rendered line, so per-character boxes in
    the PDF fall on as many distinct y rows as the on-screen line count
    (previously the whole node collapsed onto a single baseline)."""
    pytest.importorskip("reportlab")
    pdfium = pytest.importorskip("pypdfium2")
    if not _chromium_available():
        pytest.skip("playwright chromium not installed")

    screen_lines = _measure_screen_line_count(_WRAP_DECK_HTML)
    assert screen_lines >= 3  # the 340px container must actually wrap

    t = _load_thumbnail_handler()
    pdf_bytes = t.capture_pdf(_WRAP_DECK_HTML.encode("utf-8"))

    doc = pdfium.PdfDocument(pdf_bytes)
    tp = doc[0].get_textpage()
    text = tp.get_text_bounded()
    for word in ("alpha", "foxtrot", "lima"):
        assert word in text  # every wrapped line still round-trips

    # Cluster per-character baselines: chars on the same rendered line share
    # (approximately) one y; distinct clusters == rendered lines. Lines sit
    # ~33pt apart (32px * 1.4 line-height scaled to the 810pt page), so a
    # 10pt gap cleanly separates clusters without splitting glyph-height
    # jitter within a line.
    ys = []
    for i in range(tp.count_chars()):
        ch = tp.get_text_range(i, 1)
        if not ch.strip():
            continue
        l, b, r, tt = tp.get_charbox(i)
        ys.append(b)
    ys.sort()
    clusters = 1
    for a, b in zip(ys, ys[1:]):
        if b - a > 10:
            clusters += 1
    assert clusters == screen_lines
