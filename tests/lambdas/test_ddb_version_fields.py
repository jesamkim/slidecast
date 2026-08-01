"""update_version_fields: atomic per-field version updates on the deck item.

Guards against the lost-update race where two concurrent thumbnail-Lambda
runs (or Lambda vs API) read-modify-write the whole item and the last
put_item silently drops the other writer's fields.
"""
import boto3
import pytest
from moto import mock_aws

import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "shared"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lambdas", "api"))

import deck_model as dm
from ddb import DeckRepo

TABLE = "SlideDecks-test"


def _mk_table():
    ddb = boto3.resource("dynamodb", region_name="us-east-1")
    ddb.create_table(
        TableName=TABLE,
        KeySchema=[{"AttributeName": "deckId", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "deckId", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    return DeckRepo(TABLE, dynamodb_resource=ddb)


@mock_aws
def test_update_version_fields_sets_only_target_fields():
    repo = _mk_table()
    item = dm.new_deck_item("d1", "t", [], "t0")
    item = dm.add_pending_version(item, 1, "t0")
    repo.put(item)

    ok = repo.update_version_fields("d1", 1, {"thumbnailKey": "thumbnails/d1/v1.png", "sizeBytes": 42}, "t1")
    assert ok is True
    got = repo.get("d1")
    v1 = got["versions"][0]
    assert v1["thumbnailKey"] == "thumbnails/d1/v1.png"
    assert v1["sizeBytes"] == 42
    assert got["updatedAt"] == "t1"


@mock_aws
def test_update_version_fields_survives_interleaved_writer():
    """Writer A (pdf) starts from a stale read; writer B (thumbnail) lands
    in between. With atomic per-field updates both fields must persist."""
    repo = _mk_table()
    item = dm.new_deck_item("d1", "t", [], "t0")
    item = dm.add_pending_version(item, 1, "t0")
    repo.put(item)

    assert repo.update_version_fields("d1", 1, {"thumbnailKey": "thumbnails/d1/v1.png"}, "t1")
    assert repo.update_version_fields("d1", 1, {"pdfKey": "pdfs/d1/v1.pdf"}, "t2")

    v1 = repo.get("d1")["versions"][0]
    assert v1["thumbnailKey"] == "thumbnails/d1/v1.png"
    assert v1["pdfKey"] == "pdfs/d1/v1.pdf"


@mock_aws
def test_update_version_fields_targets_correct_version_among_many():
    repo = _mk_table()
    item = dm.new_deck_item("d1", "t", [], "t0")
    item = dm.add_pending_version(item, 1, "t0")
    item = dm.add_pending_version(item, 2, "t0")
    repo.put(item)

    assert repo.update_version_fields("d1", 2, {"pdfKey": "pdfs/d1/v2.pdf"}, "t1")
    got = repo.get("d1")
    by_n = {v["n"]: v for v in got["versions"]}
    assert by_n[2]["pdfKey"] == "pdfs/d1/v2.pdf"
    assert "pdfKey" not in by_n[1] or by_n[1]["pdfKey"] is None


@mock_aws
def test_update_version_fields_missing_deck_or_version_returns_false():
    repo = _mk_table()
    assert repo.update_version_fields("nope", 1, {"pdfKey": "x"}, "t1") is False
    item = dm.new_deck_item("d1", "t", [], "t0")
    item = dm.add_pending_version(item, 1, "t0")
    repo.put(item)
    assert repo.update_version_fields("d1", 9, {"pdfKey": "x"}, "t1") is False


@mock_aws
def test_thumbnail_handler_does_not_resurrect_deleted_deck(monkeypatch):
    """Hard-delete lands while the renderer works: the handler must skip
    metadata writes and never re-create the deck item."""
    import importlib
    repo = _mk_table()
    s3 = boto3.client("s3", region_name="us-east-1")
    s3.create_bucket(Bucket="bkt-test")
    s3.put_object(Bucket="bkt-test", Key="slides/gone/v1/index.html", Body=b"<html/>")

    os.environ["TABLE_NAME"] = TABLE
    os.environ["BUCKET_NAME"] = "bkt-test"
    sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lambdas", "thumbnail"))
    import handler as th
    importlib.reload(th)
    monkeypatch.setattr(th, "capture_png", lambda html: b"png")
    monkeypatch.setattr(th, "capture_pdf", lambda html: b"pdf")

    evt = {"Records": [{"s3": {"object": {"key": "slides/gone/v1/index.html"}}}]}
    th.handler(evt)
    assert repo.get("gone") is None, "deleted deck must not be resurrected"
    # Compensation delete: neither thumbnail nor PDF may survive for a
    # dead deck, even though the artifact put precedes the metadata gate.
    keys = [o["Key"] for o in s3.list_objects_v2(Bucket="bkt-test").get("Contents", [])]
    assert not any(k.startswith(("thumbnails/", "pdfs/")) for k in keys)
