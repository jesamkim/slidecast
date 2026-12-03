import json
import os
import re
import secrets
from datetime import datetime, timezone
from decimal import Decimal

import boto3

from ddb import DeckRepo
from slug import slugify
import deck_model as dm

CORS = {"Content-Type": "application/json"}


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _json_default(o):
    if isinstance(o, Decimal):
        return int(o) if o == int(o) else float(o)
    raise TypeError(f"not serializable: {type(o).__name__}")


def _resp(status: int, body: dict) -> dict:
    return {"statusCode": status, "headers": CORS, "body": json.dumps(body, default=_json_default)}


def _repo() -> DeckRepo:
    return DeckRepo(os.environ["TABLE_NAME"])


def _s3():
    return boto3.client("s3")


def _bucket() -> str:
    return os.environ["BUCKET_NAME"]


def _upload_url(deck_id: str, n: int) -> str:
    return _s3().generate_presigned_url(
        "put_object",
        Params={
            "Bucket": _bucket(),
            "Key": dm.slide_key(deck_id, n),
            "ContentType": "text/html",
        },
        ExpiresIn=300,
    )


def _method(event):
    return event["requestContext"]["http"]["method"]


def _path(event):
    return event.get("rawPath") or event["requestContext"]["http"]["path"]


def _body(event):
    raw = event.get("body")
    return json.loads(raw) if raw else {}


def _pid(event):
    return (event.get("pathParameters") or {}).get("id")


def _delete_prefix(prefix: str) -> None:
    s3 = _s3()
    bucket = _bucket()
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


_PUBLIC_COPY_KW = dict(
    MetadataDirective="REPLACE",
    ContentType="text/html",
    CacheControl="no-cache, no-store, must-revalidate",
)


def _presign_get(key: str, expires: int = 900) -> str:
    return _s3().generate_presigned_url(
        "get_object", Params={"Bucket": _bucket(), "Key": key}, ExpiresIn=expires,
    )


def _attach_thumb_urls(item: dict) -> None:
    """Mutating decorator: presigned thumbUrl per version + deck-level
    thumbUrl for the current version. Deck objects are no longer publicly
    readable through CloudFront, so every asset the SPA renders comes from
    a short-lived presigned URL minted behind the JWT authorizer."""
    cur = item.get("currentVersion")
    for v in item.get("versions", []):
        tk = v.get("thumbnailKey")
        if tk:
            v["thumbUrl"] = _presign_get(tk)
            if v.get("n") == cur:
                item["thumbUrl"] = v["thumbUrl"]


def _deck_summary(item: dict, view_counts: dict) -> dict:
    versions = item.get("versions", [])
    current_version = item.get("currentVersion")
    current = next((v for v in versions if v.get("n") == current_version), None)
    summary = {
        "deckId": item.get("deckId"),
        "title": item.get("title"),
        "tags": item.get("tags", []),
        "group": item.get("group"),
        "alias": item.get("alias"),
        "status": item.get("status"),
        "currentVersion": current_version,
        "versionCount": len(versions),
        "updatedAt": item.get("updatedAt"),
        "publicToken": item.get("publicToken"),
    }
    thumbnail_key = current.get("thumbnailKey") if current else None
    if thumbnail_key:
        summary["thumbUrl"] = _presign_get(thumbnail_key)
    summary["pdfReady"] = bool(current and current.get("pdfKey"))
    token = item.get("publicToken")
    if token in view_counts:
        summary["viewCount"] = view_counts[token]
    return summary


def handler(event, context=None):
    method = _method(event)
    path = _path(event)
    qs = event.get("queryStringParameters") or {}
    repo = _repo()

    # --- play (presigned deck HTML for the sandboxed iframe) ---
    if method == "GET" and _pid(event) and path.endswith(f"/decks/{_pid(event)}/play"):
        item = repo.get(_pid(event))
        if not item or dm.deck_type(item) != "deck":
            return _resp(404, {"error": "not found"})
        n = int(qs.get("version") or item["currentVersion"])
        if not any(v["n"] == n for v in item["versions"]):
            return _resp(404, {"error": "version not found"})
        return _resp(200, {"playUrl": _presign_get(dm.slide_key(item["deckId"], n))})

    # --- groups ---
    if method == "GET" and path == "/api/groups":
        return _resp(200, {"groups": repo.list_groups()})

    if method == "POST" and path == "/api/groups":
        name = str(_body(event).get("name") or "").strip()
        if not name:
            return _resp(400, {"error": "name required"})
        group = repo.create_group(name, now_iso())
        if group is None:
            return _resp(409, {"error": "group exists"})
        return _resp(200, {"groupId": group["groupId"], "name": group["name"]})

    if method == "DELETE" and "/api/groups/" in path:
        gid = (event.get("pathParameters") or {}).get("groupId") or path.rsplit("/", 1)[-1]
        for status in ("active", "archived"):
            for d in repo.list_by_status(status):
                if dm.deck_type(d) == "deck" and d.get("group") == gid:
                    repo.update_deck_attrs(d["deckId"], {"group": None}, now_iso())
        repo.delete(dm.group_pk(gid))
        return _resp(200, {"ok": True})

    # --- resolve ---
    if method == "GET" and "/api/resolve/" in path:
        alias = (event.get("pathParameters") or {}).get("alias") or path.rsplit("/", 1)[-1]
        item = repo.query_by_alias(alias)
        if not item:
            return _resp(404, {"error": "not found"})
        _attach_thumb_urls(item)
        return _resp(200, item)

    # --- deck group/alias assignment (before generic PUT) ---
    if method == "PUT" and path.endswith("/group"):
        item = repo.get(_pid(event))
        if not item:
            return _resp(404, {"error": "not found"})
        gid = _body(event).get("groupId")
        if gid is not None and repo.get(dm.group_pk(gid)) is None:
            return _resp(400, {"error": "group does not exist"})
        repo.update_deck_attrs(item["deckId"], {"group": gid}, now_iso())
        return _resp(200, {"ok": True})

    if method == "PUT" and path.endswith("/alias"):
        item = repo.get(_pid(event))
        if not item:
            return _resp(404, {"error": "not found"})
        raw = _body(event).get("alias")
        now = now_iso()
        if raw is None:
            old = item.get("alias")
            if old:
                repo.release_alias(old)
            repo.update_deck_attrs(item["deckId"], {"alias": None}, now)
            return _resp(200, {"ok": True})
        # slugify("") returns the "deck" fallback, so an empty/whitespace
        # alias would silently be accepted. Reject up front.
        if not isinstance(raw, str) or not raw.strip():
            return _resp(400, {"error": "empty alias"})
        alias = slugify(raw)
        if not dm.is_valid_alias(alias):
            return _resp(400, {"error": "invalid or reserved alias"})
        old = item.get("alias")
        if old == alias:
            return _resp(200, {"ok": True})
        # Atomic reservation is the source of truth for uniqueness.
        if not repo.reserve_alias(alias, item["deckId"], now):
            return _resp(409, {"error": "alias taken"})
        # Deck.put immediately after so the reservation and the deck's
        # `alias` attribute stay consistent. On the rare failure between
        # these two writes the reservation would be dangling until the
        # next set/clear/hard-delete of this deck — acceptable for a
        # personal tool.
        if old:
            repo.release_alias(old)
        repo.update_deck_attrs(item["deckId"], {"alias": alias}, now)
        return _resp(200, {"ok": True})

    # --- public resolve (unauthenticated at APIGW) ---
    if method == "GET" and "/api/public/" in path:
        token = (event.get("pathParameters") or {}).get("token") or path.rsplit("/", 1)[-1]
        res = repo.get(dm.public_pk(token))
        if not res:
            return _resp(404, {"error": "not found"})
        owner = repo.get(res["ownerDeckId"])
        if not owner or owner.get("publicToken") != token:
            # Stale reservation (unshared/re-shared/deleted deck): treat as gone.
            return _resp(404, {"error": "not found"})
        try:
            repo.increment_views(token, now_iso()[:10])
        except Exception:
            pass  # aggregation must never block playback
        return _resp(200, {"title": owner.get("title", ""), "htmlUrl": f"/public/{token}/index.html"})

    # --- share / republish / unshare (must precede generic PUT/POST/DELETE) ---
    if method == "POST" and path.endswith("/share/republish"):
        item = repo.get(_pid(event))
        if not item:
            return _resp(404, {"error": "not found"})
        token = item.get("publicToken")
        if not token:
            return _resp(400, {"error": "not shared"})
        n = item["currentVersion"]
        _s3().copy_object(
            Bucket=_bucket(),
            CopySource={"Bucket": _bucket(), "Key": dm.slide_key(item["deckId"], n)},
            Key=f"public/{token}/index.html",
            **_PUBLIC_COPY_KW,
        )
        # Update ONLY publicVersion on the existing reservation. A full
        # overwrite (put of new_public_reservation) would drop viewCount and
        # viewsByDay, resetting accumulated view counts to 0 on every
        # republish. Per spec, only re-share (unshare + share = new token)
        # resets counters.
        repo.set_public_version(token, n)
        return _resp(200, {"ok": True})

    if method == "PUT" and path.endswith("/share"):
        item = repo.get(_pid(event))
        if not item:
            return _resp(404, {"error": "not found"})
        existing = item.get("publicToken")
        if existing:
            return _resp(200, {"token": existing, "url": f"/p/{existing}"})
        n = item["currentVersion"]
        token = secrets.token_urlsafe(12)
        while not repo.reserve_public(token, item["deckId"], n, now_iso()):
            token = secrets.token_urlsafe(12)
        # Install the token BEFORE publishing the snapshot, guarded on "no
        # token yet": a concurrent share (or a hard delete) makes this fail
        # cleanly, and we compensate by releasing the unused reservation —
        # no orphaned live /public/ snapshot can exist for a token the deck
        # never adopted.
        if not repo.update_deck_attrs(
            item["deckId"], {"publicToken": token}, now_iso(),
            expect={"publicToken": None},
        ):
            repo.release_public(token)
            fresh = repo.get(item["deckId"], consistent=True)
            existing = (fresh or {}).get("publicToken")
            if existing:
                return _resp(200, {"token": existing, "url": f"/p/{existing}"})
            return _resp(409, {"error": "share conflict, retry"})
        try:
            _s3().copy_object(
                Bucket=_bucket(),
                CopySource={"Bucket": _bucket(), "Key": dm.slide_key(item["deckId"], n)},
                Key=f"public/{token}/index.html",
                **_PUBLIC_COPY_KW,
            )
        except Exception:
            # Copy failed (e.g. abandoned upload left no source object) or
            # outcome unknown. Compensate in resilience order: clear the
            # deck's token FIRST (conditional, so we never clear someone
            # else's) — once that lands, a retry mints a fresh share even
            # if the S3/reservation cleanup below fails. Each cleanup step
            # is independent so one failure doesn't skip the others.
            repo.update_deck_attrs(item["deckId"], {"publicToken": None}, now_iso(),
                                   expect={"publicToken": token})
            try:
                _delete_prefix(f"public/{token}/")
            finally:
                repo.release_public(token)
            return _resp(502, {"error": "snapshot copy failed, retry share"})
        # Post-copy ownership re-check (strongly consistent): an unshare
        # that ran between our token install and the copy has already
        # swept public/{token}/ — our late copy would silently republish
        # it. If we no longer own the token, undo the copy and fail.
        fresh = repo.get(item["deckId"], consistent=True)
        if not fresh or fresh.get("publicToken") != token:
            _delete_prefix(f"public/{token}/")
            repo.release_public(token)
            return _resp(409, {"error": "share revoked concurrently"})
        return _resp(200, {"token": token, "url": f"/p/{token}"})

    if method == "DELETE" and path.endswith("/share"):
        # Strongly consistent read: an eventual read can miss a token a
        # concurrent share just installed, skipping revocation entirely
        # while that share's post-copy ownership check still passes.
        item = repo.get(_pid(event), consistent=True)
        if not item:
            return _resp(404, {"error": "not found"})
        token = item.get("publicToken")
        if token:
            # Order matters: drop the deck's pointer first so the public
            # resolver 404s immediately and a concurrent share's post-copy
            # ownership check fails; then sweep objects and the reservation.
            repo.update_deck_attrs(item["deckId"], {"publicToken": None}, now_iso(),
                                   expect={"publicToken": token})
            _delete_prefix(f"public/{token}/")
            repo.release_public(token)
        return _resp(200, {"ok": True})

    # --- views (must precede generic single-deck GET) ---
    if method == "GET" and path.endswith("/views/export"):
        item = repo.get(_pid(event))
        if not item:
            return _resp(404, {"error": "not found"})
        token = item.get("publicToken")
        stats = repo.get_views(token) if token else {"total": 0, "byDay": {}}
        rows = sorted(stats["byDay"].items())
        fmt = qs.get("format", "csv")
        did = item["deckId"]
        if fmt == "json":
            body = json.dumps({"deckId": did, "total": stats["total"],
                               "byDay": [{"date": d, "count": c} for d, c in rows]},
                              default=_json_default)
            ct = "application/json"; ext = "json"
        else:
            lines = ["date,count"] + [f"{d},{c}" for d, c in rows]
            body = "\n".join(lines) + "\n"; ct = "text/csv"; ext = "csv"
        return {"statusCode": 200,
                "headers": {"Content-Type": ct,
                            "Content-Disposition": f'attachment; filename="{did}-views.{ext}"'},
                "body": body}

    if method == "GET" and path.endswith("/views"):
        item = repo.get(_pid(event))
        if not item:
            return _resp(404, {"error": "not found"})
        token = item.get("publicToken")
        if not token:
            return _resp(200, {"total": 0, "byDay": []})
        stats = repo.get_views(token)
        by_day = [{"date": d, "count": c} for d, c in sorted(stats["byDay"].items())]
        return _resp(200, {"total": stats["total"], "byDay": by_day})

    # --- download ---
    if method == "GET" and path.endswith("/download"):
        item = repo.get(_pid(event))
        if not item:
            return _resp(404, {"error": "not found"})
        fmt = qs.get("format", "html")
        n = int(qs.get("version") or item["currentVersion"])
        safe_title = re.sub(r"[^A-Za-z0-9._-]+", "_", item.get("title") or item["deckId"])
        deck_id = item["deckId"]
        if fmt == "pdf":
            ver = next((v for v in item["versions"] if v["n"] == n), None)
            key = ver.get("pdfKey") if ver else None
            if not key or not key.startswith(f"pdfs/{deck_id}/"):
                return _resp(409, {"error": "pdf not ready"})
            ext = "pdf"
        else:
            key = dm.slide_key(deck_id, n)
            if not key.startswith(f"slides/{deck_id}/"):
                return _resp(409, {"error": "html not ready"})
            ext = "html"
        url = _s3().generate_presigned_url(
            "get_object",
            Params={"Bucket": _bucket(), "Key": key,
                    "ResponseContentDisposition": f'attachment; filename="{safe_title}-v{n}.{ext}"'},
            ExpiresIn=300,
        )
        return _resp(200, {"downloadUrl": url})

    if method == "GET" and path == "/api/decks":
        status = qs.get("status") or "active"
        group = qs.get("group")
        decks = [d for d in repo.list_by_status(status) if dm.deck_type(d) == "deck"]
        if group is not None:
            key = None if group == "__unassigned__" else group
            decks = [d for d in decks if d.get("group") == key]
        tokens = [d["publicToken"] for d in decks if d.get("publicToken")]
        try:
            view_counts = repo.batch_get_views(tokens)
        except Exception:
            view_counts = {}
        summaries = [_deck_summary(d, view_counts) for d in decks]
        return _resp(200, {"decks": summaries})

    if method == "GET" and _pid(event) and path.endswith("/" + _pid(event)):
        item = repo.get(_pid(event))
        if not item:
            return _resp(404, {"error": "not found"})
        _attach_thumb_urls(item)
        return _resp(200, item)

    if method == "POST" and path == "/api/decks":
        body = _body(event)
        deck_id = slugify(body["filename"])
        item = repo.get(deck_id)
        now = now_iso()
        if item is None:
            item = dm.new_deck_item(deck_id, body.get("title", deck_id), body.get("tags", []), now)
            # Assign to the caller's selected group on FIRST upload only.
            # Re-uploads (existing item) must not overwrite the deck's current
            # group — the user may have already filed it elsewhere. Unknown
            # group ids are ignored (leave unassigned); don't 400 an upload
            # over a stale sidebar selection.
            group = body.get("group")
            if group and repo.get(dm.group_pk(group)) is not None:
                item = dm.set_group(item, group, now)
        # API owns version creation: persist the pending version BEFORE
        # returning the presigned URL, so a deck without a completed thumbnail
        # is still playable / recoverable. New decks are put whole (nothing
        # to clobber yet); existing decks get an atomic list_append so the
        # write cannot erase renderer-updated fields, retried on contention.
        created = False
        if repo.get(deck_id) is None:
            candidate = dm.add_pending_version(item, dm.next_version(item), now)
            if repo.create_deck(candidate):
                created = True
                n = candidate["currentVersion"]
        if not created:
            n = None
            for _ in range(3):
                fresh = repo.get(deck_id, consistent=True)
                cand = dm.next_version(fresh)
                if repo.append_pending_version(deck_id, cand, now):
                    n = cand
                    break
            if n is None:
                return _resp(409, {"error": "concurrent upload, retry"})
        return _resp(200, {"deckId": deck_id, "version": n, "uploadUrl": _upload_url(deck_id, n)})

    if method == "PUT" and path.endswith("/current"):
        item = repo.get(_pid(event))
        if not item:
            return _resp(404, {"error": "not found"})
        n = int(_body(event)["version"])
        if not any(v["n"] == n for v in item["versions"]):
            return _resp(400, {"error": f"version {n} does not exist"})
        repo.update_deck_attrs(item["deckId"], {"currentVersion": n}, now_iso())
        return _resp(200, {"ok": True})

    if method == "POST" and path.endswith("/restore"):
        item = repo.get(_pid(event))
        if not item:
            return _resp(404, {"error": "not found"})
        repo.update_deck_attrs(item["deckId"], {"status": "active"}, now_iso())
        return _resp(200, {"ok": True})

    if method == "PUT" and _pid(event) and not any(
        path.endswith(s) for s in ("/download", "/share", "/current", "/group", "/alias")
    ):
        item = repo.get(_pid(event))
        if not item:
            return _resp(404, {"error": "not found"})
        now = now_iso()
        n = None
        for _ in range(3):
            fresh = repo.get(item["deckId"], consistent=True)
            if not fresh:
                return _resp(404, {"error": "not found"})
            cand = dm.next_version(fresh)
            if repo.append_pending_version(item["deckId"], cand, now):
                n = cand
                break
        if n is None:
            return _resp(409, {"error": "concurrent upload, retry"})
        return _resp(200, {"deckId": item["deckId"], "version": n, "uploadUrl": _upload_url(item["deckId"], n)})

    if method == "DELETE" and _pid(event) and not path.endswith(("/download", "/share")):
        deck_id = _pid(event)
        item = repo.get(deck_id)
        if not item:
            return _resp(404, {"error": "not found"})
        if qs.get("hard") == "true":
            # Delete the item FIRST: the thumbnail renderer gates every
            # write on the item/version existing (conditional UpdateItem),
            # so removing the row up front guarantees an in-flight render
            # cannot regenerate artifacts after the prefix sweep below.
            repo.delete(deck_id)
            for prefix in (f"slides/{deck_id}/", f"thumbnails/{deck_id}/", f"pdfs/{deck_id}/"):
                _delete_prefix(prefix)
            token = item.get("publicToken")
            if token:
                _delete_prefix(f"public/{token}/")
                repo.release_public(token)
            alias = item.get("alias")
            if alias:
                repo.release_alias(alias)
        else:
            repo.update_deck_attrs(deck_id, {"status": "archived"}, now_iso())
        return _resp(200, {"ok": True})

    return _resp(404, {"error": "no route"})
