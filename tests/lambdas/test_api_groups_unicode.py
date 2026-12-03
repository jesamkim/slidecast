"""Group creation must work for any name, not just ASCII ones.

Group IDs used to be slugify(name), a filename helper that drops every
non [a-z0-9] character and falls back to "deck": every Korean-only name
mapped to GROUP#deck, so the second one got 409 "group exists", and
"AWS 교육" collided with "AWS 서비스" (both "aws")."""
import json
import importlib

import boto3
from moto import mock_aws

from test_api_handler_v2 import TABLE, BUCKET, _setup, _evt


def _handler(monkeypatch):
    res = boto3.resource("dynamodb", region_name="us-east-1")
    s3 = boto3.client("s3", region_name="us-east-1")
    _setup(res, s3)
    monkeypatch.setenv("TABLE_NAME", TABLE)
    monkeypatch.setenv("BUCKET_NAME", BUCKET)
    import handler as h
    importlib.reload(h)
    return h


def _create(h, name):
    r = h.handler(_evt("POST", "/api/groups", {"name": name}))
    return r["statusCode"], json.loads(r["body"])


def _names(h):
    r = h.handler(_evt("GET", "/api/groups"))
    return sorted(g["name"] for g in json.loads(r["body"])["groups"])


@mock_aws
def test_korean_only_names_each_get_their_own_group(monkeypatch):
    h = _handler(monkeypatch)
    s1, b1 = _create(h, "오픈소스/기술")
    s2, b2 = _create(h, "회의록")
    s3, b3 = _create(h, "교육 자료")
    assert (s1, s2, s3) == (200, 200, 200)
    ids = {b1["groupId"], b2["groupId"], b3["groupId"]}
    assert len(ids) == 3
    assert _names(h) == sorted(["오픈소스/기술", "회의록", "교육 자료"])


@mock_aws
def test_names_sharing_an_ascii_slug_do_not_collide(monkeypatch):
    h = _handler(monkeypatch)
    s1, b1 = _create(h, "AWS 서비스")
    s2, b2 = _create(h, "AWS 교육")
    assert (s1, s2) == (200, 200)
    assert b1["groupId"] != b2["groupId"]
    assert b1["groupId"] == "aws"  # first one keeps the readable slug


@mock_aws
def test_ascii_names_keep_their_slug_id(monkeypatch):
    h = _handler(monkeypatch)
    status, body = _create(h, "Marketing Team")
    assert status == 200 and body == {"groupId": "marketing-team", "name": "Marketing Team"}


@mock_aws
def test_name_with_slash_or_dot_is_not_truncated(monkeypatch):
    h = _handler(monkeypatch)
    status, body = _create(h, "v1.2 release/notes")
    assert status == 200
    assert body["name"] == "v1.2 release/notes"
    assert body["groupId"] == "v1-2-release-notes"


@mock_aws
def test_duplicate_name_is_409_case_insensitive(monkeypatch):
    h = _handler(monkeypatch)
    assert _create(h, "회의록")[0] == 200
    assert _create(h, "  회의록 ")[0] == 409
    assert _create(h, "Marketing")[0] == 200
    assert _create(h, "marketing")[0] == 409


@mock_aws
def test_empty_name_is_400(monkeypatch):
    h = _handler(monkeypatch)
    assert _create(h, "   ")[0] == 400
