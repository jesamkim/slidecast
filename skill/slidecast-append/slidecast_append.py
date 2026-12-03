"""Append/update/delete a self-contained HTML deck into Slidecast by writing
to S3 + DynamoDB directly with the caller's AWS credentials (no API auth).
Set AWS_PROFILE to target a profile, or rely on the default credential chain."""
import argparse
import os
import secrets
import sys
from datetime import datetime, timezone

import boto3

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "shared"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lambdas", "api"))
import deck_model as dm
from ddb import DeckRepo
from slug import slugify

DEFAULT_TABLE = "SlideDecks"

# slidecast-nav bridge: lets the viewer's bottom navigation overlay drive
# next/prev and read current/total via postMessage, without granting the
# deck iframe allow-same-origin. html-slide decks built after the engine
# update already embed a native bridge; for decks that don't (older exports
# or other tools), inject this keyboard-event shim at upload time so every
# uploaded deck supports the overlay. Idempotent via MARKER; only applied
# to decks that carry the html-slide engine signature.
#
# 3d-slide decks get a second shim (NAV_SHIM_3D) that drives window.Deck
# directly and reports position as the global beat step. 3d-slide runtimes
# built after the bridge landed in stage.js already embed it (and so contain
# "slidecast-nav"); NAV_SHIM_3D covers older builds. A 3d-slide build is
# recognised by NAV_3D_SIGNATURES, and the shim is appended as a <script>
# at the very end of the document.
NAV_MARKER = "/* slidecast-nav bridge */"
NAV_ENGINE_SIGNATURE = "fit(); show(cur);"
NAV_SHIM = r"""/* slidecast-nav bridge */
(function(){
  if (window.parent === window) return;
  function bc(){ try { window.parent.postMessage({type:"slidecast-state",cur:(location.hash.slice(1)|0)||1,total:document.querySelectorAll('.slide').length}, "*"); } catch(e){} }
  addEventListener("message", function(e){
    var d=e.data; if(!d||d.type!=="slidecast-nav")return;
    if(d.action==="next") dispatchEvent(new KeyboardEvent("keydown",{key:"ArrowRight"}));
    else if(d.action==="prev") dispatchEvent(new KeyboardEvent("keydown",{key:"ArrowLeft"}));
    else if(d.action==="ping") bc();
  });
  addEventListener("hashchange", bc);
  try {
    new MutationObserver(bc).observe(
      document.getElementById('stage') || document.body,
      { subtree: true, attributes: true, attributeFilter: ['class'] }
    );
  } catch (e) {}
})();
"""

NAV_MARKER_3D = "/* slidecast-nav bridge (3d-slide) */"
NAV_3D_SIGNATURES = ("Deck.scene(", "__deckReady")
NAV_SHIM_3D = r"""/* slidecast-nav bridge (3d-slide) */
// When the deck plays inside a Slidecast iframe (sandboxed, opaque origin), the parent's nav overlay
// sends {type:'slidecast-nav', action:'ping'|'next'|'prev'} and expects {type:'slidecast-state', cur, total}
// back. Position is the global beat step (1-based) across the whole deck. No-op when not framed.
(function () {
  if (window.parent === window) return;
  if (window.__slidecastNav3d) return; window.__slidecastNav3d = true; // one bridge per deck (native + injected shim)
  function count(d) { return (d && d.beats && d.beats.length) || 1; }
  function pos() {
    var D = window.Deck; if (!D || !D.scenes || !D.scenes.length) return null;
    var sc = D.scenes, m, si, bi = 0, total = 0, before = 0, cur = 1, i, k;
    // runtime state when the build exposes Deck.beat; older builds: parse #scene-beat from the hash
    if (typeof D.beat === 'number') { si = D.index | 0; bi = D.beat; }
    else { m = /^#(\d+)(?:-(\d+))?/.exec(location.hash || ''); si = m ? +m[1] - 1 : (D.index | 0); if (m && m[2]) bi = +m[2] - 1; }
    si = Math.max(0, Math.min(sc.length - 1, si));
    for (i = 0; i < sc.length; i++) {
      k = count(sc[i]);
      if (i < si) before += k; else if (i === si) cur = before + Math.max(0, Math.min(k - 1, bi)) + 1;
      total += k;
    }
    return { cur: cur, total: total };
  }
  function bc() {
    try { var p = pos(); if (p) window.parent.postMessage({ type: 'slidecast-state', cur: p.cur, total: p.total }, '*'); } catch (e) {}
  }
  window.addEventListener('message', function (e) {
    var d = e.data; if (e.source !== window.parent || !d || d.type !== 'slidecast-nav') return;
    if (d.action === 'ping') bc();
    else if ((d.action === 'next' || d.action === 'prev') && window.__deckReady && window.Deck) {
      try { window.Deck.setAuto(false); if (d.action === 'next') window.Deck.next(); else window.Deck.prev(); } catch (er) {}
      setTimeout(bc, 0);
    }
  });
  // every move goes through history.replaceState (no hashchange), so broadcast after it
  try {
    var H = window.history, rs = H.replaceState;
    H.replaceState = function () { var r = rs.apply(H, arguments); setTimeout(bc, 0); return r; };
  } catch (e) {}
  window.addEventListener('hashchange', bc);
  // the loading bar can outlast the parent's ping window: announce once when the deck is ready
  var tries = 0, iv = setInterval(function () {
    if (window.__deckReady) { clearInterval(iv); bc(); } else if (++tries > 480) clearInterval(iv);
  }, 250);
})();
"""


def is_3d_slide_deck(body: str) -> bool:
    return all(sig in body for sig in NAV_3D_SIGNATURES)


def append_script_at_end(body: str, js: str) -> str:
    """Append <script>js</script> at the very end of the document.

    Not "before the last </body>": when the real </body> is omitted, the
    last match can sit inside a JS string (stage.js writes '<body ...>'
    markup into its notes popup), and splicing there would break the
    deck's script. After </html> the parser still places the element in
    <body> and runs it."""
    return body + "<script>" + js + "</script>\n"


def ensure_nav_bridge(html: bytes) -> bytes:
    """Return html with the slidecast-nav bridge injected if it's an
    html-slide engine deck or a 3d-slide deck that lacks one. No-op (returns
    input) for decks already carrying a bridge, other decks, or non-UTF-8
    bytes."""
    try:
        body = html.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return html
    # Skip if a bridge is already present in ANY form. Both the shim and the
    # native bridge that newer html-slide engines embed reference the
    # "slidecast-nav" message type, so its mere presence means a bridge is
    # wired. Injecting a second one would double-broadcast state and
    # double-advance on next/prev. Decks that are neither html-slide (engine
    # signature) nor 3d-slide (NAV_3D_SIGNATURES) are left alone.
    if "slidecast-nav" in body:
        return html
    if NAV_ENGINE_SIGNATURE not in body:
        if not is_3d_slide_deck(body):
            return html
        patched = append_script_at_end(body, NAV_SHIM_3D)
        if patched == body or NAV_MARKER_3D not in patched:
            return html
        return patched.encode("utf-8")
    patched = body.replace(
        NAV_ENGINE_SIGNATURE, NAV_SHIM + "      " + NAV_ENGINE_SIGNATURE, 1
    )
    if patched == body or NAV_MARKER not in patched or "</html>" not in patched:
        return html
    return patched.encode("utf-8")


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _capture_local(html: bytes) -> bytes:
    from playwright.sync_api import sync_playwright
    import tempfile
    with tempfile.NamedTemporaryFile(suffix=".html", delete=False) as f:
        f.write(html); p = f.name
    with sync_playwright() as pw:
        b = pw.chromium.launch(args=["--no-sandbox"])
        page = b.new_page(viewport={"width": 1920, "height": 1080})
        page.goto(f"file://{p}"); page.wait_for_timeout(1200)
        png = page.screenshot(type="png"); b.close()
    return png


def resolve_target(repo: DeckRepo, deck_id: str) -> int:
    item = repo.get(deck_id)
    # Monotonic: max existing version + 1. Prevents overwriting an
    # immutable prior version after rolling currentVersion back.
    return dm.next_version(item) if item else 1


def append(html_path, table=DEFAULT_TABLE, bucket=None, dynamodb=None, s3=None,
           capture=None, title=None, tags=None, group=None, alias=None):
    bucket = bucket or os.environ["BUCKET_NAME"]
    s3 = s3 or boto3.client("s3")
    res = dynamodb or boto3.resource("dynamodb")
    capture = capture or _capture_local
    repo = DeckRepo(table, res)

    deck_id = slugify(html_path)
    n = resolve_target(repo, deck_id)

    # Validate + atomically reserve the alias BEFORE any S3 upload.
    # Otherwise a rejected alias would leave orphan slide/thumbnail
    # objects in the bucket (and trigger the thumbnail S3 event).
    aslug = None
    prior_alias = None
    if alias is not None:
        if not isinstance(alias, str) or not alias.strip():
            raise SystemExit("empty alias")
        aslug = slugify(alias)
        if not dm.is_valid_alias(aslug):
            raise SystemExit(f"invalid or reserved alias: {alias}")
        existing = repo.get(deck_id)
        prior_alias = existing.get("alias") if existing else None
        if prior_alias != aslug:
            if not repo.reserve_alias(aslug, deck_id, now_iso()):
                raise SystemExit(f"alias '{aslug}' already taken")

    html = open(html_path, "rb").read()
    html = ensure_nav_bridge(html)

    # Register the version as pending in DynamoDB BEFORE the HTML upload,
    # the same order the web API uses. The S3 put fires the thumbnail
    # Lambda, which needs version n to exist: if it ran first,
    # update_version_fields would fail, it would delete the thumbnail and
    # skip the PDF for good.
    existing_item = repo.get(deck_id)
    item = existing_item or dm.new_deck_item(
        deck_id, title or deck_id, tags or [], now_iso())
    item = dm.add_pending_version(item, n, now_iso())
    # An existing deck keeps playing its current version until the new HTML
    # is actually stored: if the upload below fails, currentVersion must not
    # point at a version with no object behind it.
    prior_current = existing_item.get("currentVersion") if existing_item else None
    if prior_current is not None:
        item["currentVersion"] = prior_current

    if group is not None:
        # --group takes a group NAME (existing or new) or an existing group id.
        found = repo.find_group_by_name(group) or repo.get(dm.group_pk(group.strip()))
        if found is None:
            found = repo.create_group(group, now_iso()) or repo.find_group_by_name(group)
        item = dm.set_group(item, found["groupId"], now_iso())

    if aslug is not None:
        if prior_alias and prior_alias != aslug:
            repo.release_alias(prior_alias)
        item = dm.set_alias(item, aslug, now_iso())

    repo.put(item)

    # Deck HTML uses no-cache (not immutable): a re-share, retrofit, or
    # re-upload must be picked up without waiting on a stale browser copy.
    # The thumbnail PNG below stays immutable (its bytes never change).
    s3.put_object(Bucket=bucket, Key=dm.slide_key(deck_id, n), Body=html,
                  ContentType="text/html",
                  CacheControl="no-cache")
    if prior_current is not None and not repo.update_deck_attrs(
            deck_id, {"currentVersion": n}, now_iso()):
        print(f"warning: could not switch {deck_id} to v{n}", file=sys.stderr)

    # 3d-slide decks: no local capture. _capture_local has no GL flags and
    # waits 1.2 s, so it would store the loading screen; the thumbnail
    # Lambda renders these decks itself and fills the version fields.
    try:
        is_3d = is_3d_slide_deck(html.decode("utf-8", errors="strict"))
    except UnicodeDecodeError:
        is_3d = False
    if not is_3d:
        # The version is already published; a local thumbnail failure must
        # not make the CLI report failure (a retry would mint a new version).
        # The thumbnail Lambda renders one from the same S3 event anyway.
        try:
            png = capture(html)
            tkey = dm.thumb_key(deck_id, n)
            s3.put_object(Bucket=bucket, Key=tkey, Body=png, ContentType="image/png",
                          CacheControl="public, max-age=31536000, immutable")
            if not repo.update_version_fields(
                    deck_id, n, {"thumbnailKey": tkey, "sizeBytes": len(html)}, now_iso()):
                print(f"warning: could not record thumbnail for {deck_id} v{n}",
                      file=sys.stderr)
        except Exception as e:  # noqa: BLE001
            print(f"warning: local thumbnail failed for {deck_id} v{n}: {e!r}",
                  file=sys.stderr)
    return deck_id, n


def new_group(name, table=DEFAULT_TABLE, dynamodb=None):
    repo = DeckRepo(table, dynamodb or boto3.resource("dynamodb"))
    if not name.strip():
        raise SystemExit("empty group name")
    group = repo.create_group(name, now_iso())
    if group is None:
        raise SystemExit(f"group already exists: {name.strip()}")
    return group["groupId"]


def del_group(group_id, table=DEFAULT_TABLE, dynamodb=None):
    repo = DeckRepo(table, dynamodb or boto3.resource("dynamodb"))
    for status in ("active", "archived"):
        for d in repo.list_by_status(status):
            if dm.deck_type(d) == "deck" and d.get("group") == group_id:
                repo.put(dm.set_group(d, None, now_iso()))
    repo.delete(dm.group_pk(group_id))


def rollback(deck_id, n, table=DEFAULT_TABLE, dynamodb=None):
    repo = DeckRepo(table, dynamodb or boto3.resource("dynamodb"))
    item = repo.get(deck_id)
    if not item:
        raise SystemExit(f"deck not found: {deck_id}")
    repo.put(dm.set_current(item, n, now_iso()))


def soft_delete(deck_id, table=DEFAULT_TABLE, dynamodb=None):
    repo = DeckRepo(table, dynamodb or boto3.resource("dynamodb"))
    item = repo.get(deck_id)
    if not item:
        raise SystemExit(f"deck not found: {deck_id}")
    repo.put(dm.set_status(item, "archived", now_iso()))


def _delete_prefix(s3, bucket: str, prefix: str) -> None:
    token = None
    while True:
        kwargs = {"Bucket": bucket, "Prefix": prefix}
        if token:
            kwargs["ContinuationToken"] = token
        resp = s3.list_objects_v2(**kwargs)
        keys = [{"Key": o["Key"]} for o in resp.get("Contents", [])]
        if keys:
            s3.delete_objects(Bucket=bucket, Delete={"Objects": keys})
        if resp.get("IsTruncated"):
            token = resp.get("NextContinuationToken")
        else:
            break


def share(deck_id, table=DEFAULT_TABLE, bucket=None, dynamodb=None, s3=None) -> str:
    bucket = bucket or os.environ["BUCKET_NAME"]
    s3 = s3 or boto3.client("s3")
    repo = DeckRepo(table, dynamodb or boto3.resource("dynamodb"))
    item = repo.get(deck_id)
    if not item:
        raise SystemExit(f"deck not found: {deck_id}")
    existing = item.get("publicToken")
    if existing:
        return f"/p/{existing}"
    n = item.get("currentVersion")
    while True:
        token = secrets.token_urlsafe(12)
        if repo.reserve_public(token, deck_id, n, now_iso()):
            break
    s3.copy_object(
        Bucket=bucket,
        Key=f"public/{token}/index.html",
        CopySource={"Bucket": bucket, "Key": dm.slide_key(deck_id, n)},
        MetadataDirective="REPLACE",
        ContentType="text/html",
        CacheControl="no-cache, no-store, must-revalidate",
    )
    repo.put(dm.set_public_token(item, token, now_iso()))
    return f"/p/{token}"


def unshare(deck_id, table=DEFAULT_TABLE, bucket=None, dynamodb=None, s3=None) -> None:
    bucket = bucket or os.environ["BUCKET_NAME"]
    s3 = s3 or boto3.client("s3")
    repo = DeckRepo(table, dynamodb or boto3.resource("dynamodb"))
    item = repo.get(deck_id)
    if not item:
        raise SystemExit(f"deck not found: {deck_id}")
    token = item.get("publicToken")
    if token:
        _delete_prefix(s3, bucket, f"public/{token}/")
        repo.release_public(token)
    repo.put(dm.set_public_token(item, None, now_iso()))


def views(deck_id, table=DEFAULT_TABLE, dynamodb=None) -> dict:
    repo = DeckRepo(table, dynamodb or boto3.resource("dynamodb"))
    item = repo.get(deck_id)
    token = item.get("publicToken") if item else None
    if not token:
        return {"total": 0, "byDay": {}}
    return repo.get_views(token)


def hard_delete(deck_id, table=DEFAULT_TABLE, bucket=None, dynamodb=None, s3=None):
    bucket = bucket or os.environ["BUCKET_NAME"]
    s3 = s3 or boto3.client("s3")
    repo = DeckRepo(table, dynamodb or boto3.resource("dynamodb"))
    item = repo.get(deck_id)
    prefixes = [f"slides/{deck_id}/", f"thumbnails/{deck_id}/", f"pdfs/{deck_id}/"]
    token = item.get("publicToken") if item else None
    if token:
        prefixes.append(f"public/{token}/")
    for prefix in prefixes:
        _delete_prefix(s3, bucket, prefix)
    if token:
        repo.release_public(token)
    if item and item.get("alias"):
        repo.release_alias(item["alias"])
    repo.delete(deck_id)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("html", nargs="?")
    ap.add_argument("--title")
    ap.add_argument("--tags")
    ap.add_argument("--group")
    ap.add_argument("--alias")
    ap.add_argument("--new-group", dest="new_group", metavar="NAME")
    ap.add_argument("--del-group", dest="del_group", metavar="GROUPID")
    ap.add_argument("--rollback", nargs=2, metavar=("DECK", "N"))
    ap.add_argument("--delete", metavar="DECK")
    ap.add_argument("--hard", action="store_true")
    ap.add_argument("--share", metavar="DECK")
    ap.add_argument("--unshare", metavar="DECK")
    ap.add_argument("--views", metavar="DECK")
    a = ap.parse_args()
    table = os.environ.get("SLIDECAST_TABLE", DEFAULT_TABLE)
    if a.rollback:
        rollback(a.rollback[0], int(a.rollback[1]), table)
        return
    if a.delete:
        if a.hard:
            hard_delete(a.delete, table)
        else:
            soft_delete(a.delete, table)
        return
    if a.share:
        print(share(a.share, table))
        return
    if a.unshare:
        unshare(a.unshare, table)
        print(f"unshared: {a.unshare}")
        return
    if a.views:
        stats = views(a.views, table)
        print(f"total: {stats['total']}")
        for day in sorted(stats["byDay"].keys()):
            print(f"{day}: {stats['byDay'][day]}")
        return
    if a.new_group:
        gid = new_group(a.new_group, table)
        print(f"group created: {gid}")
        return
    if a.del_group:
        del_group(a.del_group, table)
        print(f"group deleted: {a.del_group}")
        return
    if a.html:
        tags = a.tags.split(",") if a.tags else []
        deck_id, n = append(a.html, table, title=a.title, tags=tags,
                            group=a.group, alias=a.alias)
        print(f"uploaded: {deck_id} v{n}")
        return
    ap.print_help()


if __name__ == "__main__":
    main()
