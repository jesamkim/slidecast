#!/usr/bin/env python3
"""Retrofit already-uploaded slide decks with the Slidecast postMessage bridge.

Scans s3://<BucketName>/slides/**/index.html and public/**/index.html and
injects a small navigation bridge shim so the deck can be driven by a parent
viewer via postMessage:

- html-slide decks (engine signature `fit(); show(cur);`): SHIM goes in front
  of that call.
- 3d-slide decks (built output contains both `Deck.scene(` and `__deckReady`)
  built before stage.js carried its native bridge: SHIM_3D is appended as a
  <script> at the very end of the document. It drives
  window.Deck and reports position as the global beat step.

Idempotent: any file already containing "slidecast-nav" (either shim or a
native bridge) is skipped. Files matching neither signature are logged as
"unsupported" and left untouched.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


MARKER = "/* slidecast-nav bridge */"
ENGINE_SIGNATURE = "fit(); show(cur);"

SHIM = r"""/* slidecast-nav bridge */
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

MARKER_3D = "/* slidecast-nav bridge (3d-slide) */"
SIGNATURES_3D = ("Deck.scene(", "__deckReady")

SHIM_3D = r"""/* slidecast-nav bridge (3d-slide) */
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


def read_bucket_name() -> str:
    outputs_path = Path(__file__).resolve().parent.parent / "cdk-outputs.json"
    with outputs_path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    for stack_name, outputs in data.items():
        if "BucketName" in outputs:
            return outputs["BucketName"]
    raise RuntimeError("BucketName not found in cdk-outputs.json")


def build_patched(body: str) -> str:
    injection = SHIM + "      " + ENGINE_SIGNATURE
    return body.replace(ENGINE_SIGNATURE, injection, 1)


def is_3d_slide_deck(body: str) -> bool:
    return all(sig in body for sig in SIGNATURES_3D)


def build_patched_3d(body: str) -> str:
    """Append <script>SHIM_3D</script> at the very end of the document.

    Not "before the last </body>": with the real </body> omitted, the last
    match can sit inside a JS string and splicing there would break the
    deck's script. After </html> the parser still runs it in <body>."""
    return body + "<script>" + SHIM_3D + "</script>\n"


def is_valid_html(body: str) -> bool:
    return len(body) > 0 and "</html>" in body.lower()


def process(dry_run: bool) -> int:
    import boto3  # imported lazily so --help works without AWS deps

    bucket = read_bucket_name()
    # Honor the caller's AWS credentials: use AWS_PROFILE if set, otherwise
    # fall back to the default credential chain (profile_name=None).
    session = boto3.Session(
        profile_name=os.environ.get("AWS_PROFILE"),
        region_name=os.environ.get("AWS_DEFAULT_REGION")
        or os.environ.get("AWS_REGION")
        or "us-east-1",
    )
    s3 = session.client("s3")

    # Patch both the canonical decks under slides/ (played by the authed
    # /s/{alias} viewer) AND the per-share snapshots under public/{token}/
    # (played by the public /p/{token} viewer). The public copy is a
    # separate object made at share time, so it needs the bridge too.
    keys: list[str] = []
    paginator = s3.get_paginator("list_objects_v2")
    for prefix in ("slides/", "public/"):
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
            for obj in page.get("Contents", []) or []:
                key = obj["Key"]
                if key.endswith("/index.html"):
                    keys.append(key)

    counts = {"patch": 0, "patch-3d": 0, "skip": 0, "unsupported": 0, "invalid": 0}
    for key in keys:
        head = s3.head_object(Bucket=bucket, Key=key)
        cache_control = head.get("CacheControl")
        raw = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
        try:
            body = raw.decode("utf-8", errors="strict")
        except UnicodeDecodeError as e:
            counts["unsupported"] += 1
            print(f"unsupported (non-utf8) {key}  ({e})")
            continue

        # Skip if a bridge is already present in ANY form. Both shims (MARKER,
        # MARKER_3D) and the native bridges that newer html-slide engines and
        # 3d-slide runtimes embed reference the "slidecast-nav" message type, so its mere
        # presence means a bridge is wired. Patching again would inject a
        # second bridge that double-broadcasts and double-advances.
        if "slidecast-nav" in body:
            counts["skip"] += 1
            print(f"skip-already-patched  {key}")
            continue

        if ENGINE_SIGNATURE in body:
            kind, marker = "patch", MARKER
            new_body = build_patched(body)
        elif is_3d_slide_deck(body):
            kind, marker = "patch-3d", MARKER_3D
            new_body = build_patched_3d(body)
        else:
            counts["unsupported"] += 1
            print(f"unsupported           {key}")
            continue

        if not is_valid_html(new_body):
            counts["invalid"] += 1
            print(f"invalid-skip          {key}")
            continue

        if new_body == body or marker not in new_body:
            counts["invalid"] += 1
            print(f"invalid-noop          {key}")
            continue

        if dry_run:
            counts[kind] += 1
            print(f"{kind + ' (dry-run)':<22}{key}")
            continue

        put_kwargs = {
            "Bucket": bucket,
            "Key": key,
            "Body": new_body.encode("utf-8"),
            "ContentType": "text/html",
            # Deck HTML must always revalidate so a re-share or retrofit is
            # picked up without waiting on a browser cache. Preserve an
            # explicit existing policy; otherwise default to no-cache
            # (these objects were stored with no Cache-Control at all,
            # which lets browsers hold a stale copy past a CF invalidation).
            "CacheControl": cache_control or "no-cache",
        }
        s3.put_object(**put_kwargs)
        counts[kind] += 1
        print(f"{kind:<22}{key}")

    print()
    print(
        f"Summary: patch={counts['patch']} patch-3d={counts['patch-3d']} "
        f"skip={counts['skip']} "
        f"unsupported={counts['unsupported']} invalid={counts['invalid']}"
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Retrofit uploaded slide decks with the Slidecast postMessage nav bridge.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Classify keys as patch/skip/unsupported without writing to S3.",
    )
    args = parser.parse_args()
    return process(dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
