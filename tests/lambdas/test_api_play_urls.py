"""Play/thumbnail presigned-URL surface: decks are no longer served by
bare CloudFront paths, so the API must hand authenticated clients
presigned S3 URLs for playback and thumbnails."""
import sys, os, json
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lambdas", "api"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "shared"))
import boto3, importlib
from moto import mock_aws

TABLE, BUCKET = "SlideDecks", "slidecast-test"


def _setup(res, s3):
    res.create_table(
        TableName=TABLE,
        AttributeDefinitions=[
            {"AttributeName": "deckId", "AttributeType": "S"},
            {"AttributeName": "status", "AttributeType": "S"},
            {"AttributeName": "updatedAt", "AttributeType": "S"},
            {"AttributeName": "alias", "AttributeType": "S"},
        ],
        KeySchema=[{"AttributeName": "deckId", "KeyType": "HASH"}],
        GlobalSecondaryIndexes=[
            {"IndexName": "byUpdatedAt",
             "KeySchema": [{"AttributeName": "status", "KeyType": "HASH"},
                           {"AttributeName": "updatedAt", "KeyType": "RANGE"}],
             "Projection": {"ProjectionType": "ALL"}},
            {"IndexName": "byAlias",
             "KeySchema": [{"AttributeName": "alias", "KeyType": "HASH"}],
             "Projection": {"ProjectionType": "ALL"}},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    s3.create_bucket(Bucket=BUCKET)


def _evt(method, path, body=None, pp=None, qs=None):
    return {"requestContext": {"http": {"method": method, "path": path}},
            "rawPath": path, "pathParameters": pp or {},
            "queryStringParameters": qs or {},
            "body": json.dumps(body) if body is not None else None}


def _seed(res, s3, deck_id="a", n=1):
    from ddb import DeckRepo
    import deck_model as dm
    repo = DeckRepo(TABLE, res)
    item = dm.new_deck_item(deck_id, "T", [], "t0")
    item = dm.add_pending_version(item, n, "t1")
    item = dm.set_version_thumbnail(item, n, dm.thumb_key(deck_id, n), 10, "t2")
    repo.put(item)
    s3.put_object(Bucket=BUCKET, Key=dm.slide_key(deck_id, n),
                  Body=b"<html>hi</html>", ContentType="text/html")
    return repo


def _handler():
    os.environ["TABLE_NAME"] = TABLE
    os.environ["BUCKET_NAME"] = BUCKET
    import handler as h
    importlib.reload(h)
    return h


@mock_aws
def test_play_route_returns_presigned_url():
    res = boto3.resource("dynamodb", region_name="us-east-1")
    s3 = boto3.client("s3", region_name="us-east-1")
    _setup(res, s3); _seed(res, s3)
    h = _handler()
    out = h.handler(_evt("GET", "/api/decks/a/play", pp={"id": "a"}, qs={"version": "1"}))
    assert out["statusCode"] == 200
    url = json.loads(out["body"])["playUrl"]
    assert "slides/a/v1/index.html" in url and "Signature" in url


@mock_aws
def test_play_route_defaults_to_current_version_and_404s_unknown():
    res = boto3.resource("dynamodb", region_name="us-east-1")
    s3 = boto3.client("s3", region_name="us-east-1")
    _setup(res, s3); _seed(res, s3)
    h = _handler()
    out = h.handler(_evt("GET", "/api/decks/a/play", pp={"id": "a"}))
    assert out["statusCode"] == 200
    assert "slides/a/v1/index.html" in json.loads(out["body"])["playUrl"]
    out = h.handler(_evt("GET", "/api/decks/nope/play", pp={"id": "nope"}))
    assert out["statusCode"] == 404


@mock_aws
def test_deck_list_is_summary_and_detail_keeps_full_presigned_versions(monkeypatch):
    res = boto3.resource("dynamodb", region_name="us-east-1")
    s3 = boto3.client("s3", region_name="us-east-1")
    _setup(res, s3)
    repo = _seed(res, s3)
    import deck_model as dm
    item = dm.add_pending_version(repo.get("a"), 2, "t3")
    item = dm.set_version_thumbnail(item, 2, dm.thumb_key("a", 2), 20, "t4")
    repo.put(item)
    assert repo.reserve_public("tok", "a", 2, "t4")
    assert repo.update_deck_attrs("a", {"publicToken": "tok"}, "t5")
    repo.increment_views("tok", "2026-08-01")
    h = _handler()

    presigned = []
    real_presign = h._presign_get
    monkeypatch.setattr(h, "_presign_get", lambda key, expires=900: presigned.append(key) or f"signed:{key}")
    out = h.handler(_evt("GET", "/api/decks"))
    deck = json.loads(out["body"])["decks"][0]
    assert set(deck) == {
        "deckId", "title", "tags", "group", "alias", "status",
        "currentVersion", "versionCount", "thumbUrl", "viewCount",
        "updatedAt", "publicToken", "pdfReady",
    }
    assert deck["versionCount"] == 2
    assert deck["viewCount"] == 1
    assert deck["thumbUrl"] == "signed:thumbnails/a/v2.png"
    assert presigned == ["thumbnails/a/v2.png"]

    monkeypatch.setattr(h, "_presign_get", real_presign)
    out = h.handler(_evt("GET", "/api/decks/a", pp={"id": "a"}))
    detail = json.loads(out["body"])
    assert len(detail["versions"]) == 2
    assert all("Signature" in version["thumbUrl"] for version in detail["versions"])
    # legacy bare CloudFront path must be gone from the play surface
    assert all("url" not in version for version in detail["versions"])


@mock_aws
def test_share_race_loser_releases_reservation_and_returns_winner_token():
    """Two concurrent shares: the loser's conditional install fails, its
    reservation is released, and the caller gets the winning token."""
    res = boto3.resource("dynamodb", region_name="us-east-1")
    s3 = boto3.client("s3", region_name="us-east-1")
    _setup(res, s3); _seed(res, s3)
    h = _handler()
    import deck_model as dm
    from ddb import DeckRepo
    repo = DeckRepo(TABLE, res)
    # winner already installed a token (simulates the interleaved winner)
    assert repo.reserve_public("winner-tok", "a", 1, "t1")
    assert repo.update_deck_attrs("a", {"publicToken": "winner-tok"}, "t1",
                                  expect={"publicToken": None})
    out = h.handler(_evt("PUT", "/api/decks/a/share", pp={"id": "a"}))
    body = json.loads(out["body"])
    assert out["statusCode"] == 200 and body["token"] == "winner-tok"


@mock_aws
def test_public_resolver_rejects_stale_reservation():
    """A reservation whose owner deck no longer points at it must 404."""
    res = boto3.resource("dynamodb", region_name="us-east-1")
    s3 = boto3.client("s3", region_name="us-east-1")
    _setup(res, s3); _seed(res, s3)
    h = _handler()
    from ddb import DeckRepo
    repo = DeckRepo(TABLE, res)
    assert repo.reserve_public("stale-tok", "a", 1, "t1")
    # deck never adopted (or dropped) the token -> resolver must refuse
    out = h.handler(_evt("GET", "/api/public/stale-tok", pp={"token": "stale-tok"}))
    assert out["statusCode"] == 404


@mock_aws
def test_share_copy_failure_compensates_fully():
    """Source HTML missing (abandoned upload): share must fail, and leave
    no token, no reservation, no public prefix behind."""
    res = boto3.resource("dynamodb", region_name="us-east-1")
    s3 = boto3.client("s3", region_name="us-east-1")
    _setup(res, s3)
    # seed WITHOUT the slides object -> copy_object will fail
    from ddb import DeckRepo
    import deck_model as dm
    repo = DeckRepo(TABLE, res)
    item = dm.new_deck_item("a", "T", [], "t0")
    item = dm.add_pending_version(item, 1, "t1")
    repo.put(item)
    h = _handler()
    out = h.handler(_evt("PUT", "/api/decks/a/share", pp={"id": "a"}))
    assert out["statusCode"] == 502
    fresh = repo.get("a")
    assert fresh.get("publicToken") in (None, "")
    # no reservation rows left
    scan = res.Table(TABLE).scan()["Items"]
    assert not any(str(i["deckId"]).startswith("PUBLIC#") for i in scan)


@mock_aws
def test_unshare_share_race_post_copy_check_revokes():
    """Simulates the unshare-wins race: after share installed its token,
    unshare cleared it before the copy's ownership re-check. The share
    call must revoke (409) and leave no live public object."""
    res = boto3.resource("dynamodb", region_name="us-east-1")
    s3 = boto3.client("s3", region_name="us-east-1")
    _setup(res, s3); _seed(res, s3)
    h = _handler()
    import handler as hh

    class RacingS3:
        def __init__(self, real):
            self._real = real
        def copy_object(self, **kw):
            # unshare lands mid-share: drive the REAL DELETE handler so the
            # test exercises its read-consistency and cleanup ordering too
            out = h.handler(_evt("DELETE", "/api/decks/a/share", pp={"id": "a"}))
            assert out["statusCode"] == 200
            return self._real.copy_object(**kw)
        def __getattr__(self, name):
            return getattr(self._real, name)

    real_s3 = hh._s3
    hh._s3 = lambda: RacingS3(real_s3())
    try:
        out = h.handler(_evt("PUT", "/api/decks/a/share", pp={"id": "a"}))
    finally:
        hh._s3 = real_s3
    assert out["statusCode"] == 409
    keys = [o["Key"] for o in s3.list_objects_v2(Bucket=BUCKET).get("Contents", [])]
    assert not any(k.startswith("public/") for k in keys), "no live snapshot may remain"


@mock_aws
def test_share_copy_failure_token_cleared_even_if_prefix_sweep_fails():
    """Compensation resilience: when the S3 prefix sweep itself blows up,
    the deck token must already be cleared and the reservation still
    released, so a retry mints a fresh share."""
    res = boto3.resource("dynamodb", region_name="us-east-1")
    s3 = boto3.client("s3", region_name="us-east-1")
    _setup(res, s3)
    from ddb import DeckRepo
    import deck_model as dm
    repo = DeckRepo(TABLE, res)
    item = dm.new_deck_item("a", "T", [], "t0")
    item = dm.add_pending_version(item, 1, "t1")
    repo.put(item)  # no slides object -> copy fails
    h = _handler()
    import handler as hh
    real_dp = hh._delete_prefix
    hh._delete_prefix = lambda prefix: (_ for _ in ()).throw(RuntimeError("sweep failed"))
    try:
        try:
            out = h.handler(_evt("PUT", "/api/decks/a/share", pp={"id": "a"}))
        except RuntimeError:
            out = None  # sweep exception may propagate; state matters, not the response
    finally:
        hh._delete_prefix = real_dp
    fresh = repo.get("a")
    assert fresh.get("publicToken") in (None, "")
    scan = res.Table(TABLE).scan()["Items"]
    assert not any(str(i["deckId"]).startswith("PUBLIC#") for i in scan)
