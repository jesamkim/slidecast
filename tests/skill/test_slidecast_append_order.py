"""append() registers the pending version in DynamoDB before the HTML put
(which fires the thumbnail Lambda), and skips local capture for 3d-slide
decks while still registering the version."""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "skill", "slidecast-append"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lambdas", "api"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "shared"))

import boto3
from moto import mock_aws

import deck_model as dm
from ddb import DeckRepo

from test_slidecast_append_v2 import TABLE, BUCKET, _mk

DECK_3D = (
    b"<!doctype html><html><body><script>window.__deckReady=false;</script>"
    b"<script>Deck.scene({ id: 'a', beats: [{dur:1}] });</script></body></html>"
)


class _RecordingS3:
    """Wraps a real (moto) client; on every put_object records the DDB item
    as it stands at that moment."""

    def __init__(self, real, repo, deck_id):
        self._real, self._repo, self._deck_id = real, repo, deck_id
        self.puts = []

    def __getattr__(self, name):
        return getattr(self._real, name)

    def put_object(self, **kw):
        self.puts.append((kw["Key"], self._repo.get(self._deck_id, consistent=True)))
        return self._real.put_object(**kw)


def _write(name, body):
    path = os.path.join(tempfile.mkdtemp(), name)
    with open(path, "wb") as f:
        f.write(body)
    return path


@mock_aws
def test_pending_version_exists_before_html_put():
    res = boto3.resource("dynamodb", region_name="us-east-1")
    real = boto3.client("s3", region_name="us-east-1")
    _mk(res, real)
    import slidecast_append as sa
    repo = DeckRepo(TABLE, res)
    s3 = _RecordingS3(real, repo, "ord1")
    sa.append(_write("ord1.html", b"<html>deck</html>"), TABLE, BUCKET,
              dynamodb=res, s3=s3, capture=lambda h: b"PNG")

    keys = [k for k, _ in s3.puts]
    assert keys == [dm.slide_key("ord1", 1), dm.thumb_key("ord1", 1)]
    _, at_html = s3.puts[0]
    assert at_html is not None
    v = next(v for v in at_html["versions"] if v["n"] == 1)
    assert at_html["currentVersion"] == 1 and v["thumbnailKey"] is None
    # filled after the local capture
    final = repo.get("ord1")
    v = next(v for v in final["versions"] if v["n"] == 1)
    assert v["thumbnailKey"] == dm.thumb_key("ord1", 1)
    assert v["sizeBytes"] == len(b"<html>deck</html>")


@mock_aws
def test_3d_deck_skips_local_capture_but_registers_version():
    res = boto3.resource("dynamodb", region_name="us-east-1")
    real = boto3.client("s3", region_name="us-east-1")
    _mk(res, real)
    import slidecast_append as sa
    repo = DeckRepo(TABLE, res)
    s3 = _RecordingS3(real, repo, "ord3d")

    def no_capture(html):
        raise AssertionError("local capture must not run for 3d-slide decks")

    _, n = sa.append(_write("ord3d.html", DECK_3D), TABLE, BUCKET,
                     dynamodb=res, s3=s3, capture=no_capture)
    assert n == 1
    assert [k for k, _ in s3.puts] == [dm.slide_key("ord3d", 1)]  # no thumbnail put
    assert s3.puts[0][1] is not None  # pending version written before the put
    item = repo.get("ord3d")
    assert item["currentVersion"] == 1
    v = next(v for v in item["versions"] if v["n"] == 1)
    assert v["thumbnailKey"] is None  # left for the thumbnail Lambda
    body = real.get_object(Bucket=BUCKET, Key=dm.slide_key("ord3d", 1))["Body"].read()
    assert sa.NAV_MARKER_3D.encode() in body  # bridge injected at upload


class _FailingHtmlS3(_RecordingS3):
    def put_object(self, **kw):
        if kw["Key"].endswith("/index.html"):
            raise RuntimeError("upload refused")
        return super().put_object(**kw)


@mock_aws
def test_failed_upload_keeps_existing_deck_on_its_current_version():
    import pytest
    import slidecast_append as sa
    res = boto3.resource("dynamodb", region_name="us-east-1")
    s3 = boto3.client("s3", region_name="us-east-1")
    _mk(res, s3)
    repo = DeckRepo(TABLE, res)
    path = _write("keepcur.html", b"<html>v1</html>")
    sa.append(path, TABLE, BUCKET, dynamodb=res, s3=s3, capture=lambda h: b"\x89PNG")
    assert repo.get("keepcur")["currentVersion"] == 1
    failing = _FailingHtmlS3(s3, repo, "keepcur")
    with pytest.raises(RuntimeError):
        sa.append(path, TABLE, BUCKET, dynamodb=res, s3=failing, capture=lambda h: b"\x89PNG")
    item = repo.get("keepcur", consistent=True)
    assert item["currentVersion"] == 1  # still plays v1
    assert any(v["n"] == 2 for v in item["versions"])  # v2 reserved as pending


@mock_aws
def test_successful_upload_switches_existing_deck_to_new_version():
    import slidecast_append as sa
    res = boto3.resource("dynamodb", region_name="us-east-1")
    s3 = boto3.client("s3", region_name="us-east-1")
    _mk(res, s3)
    repo = DeckRepo(TABLE, res)
    path = _write("switch.html", b"<html>v1</html>")
    sa.append(path, TABLE, BUCKET, dynamodb=res, s3=s3, capture=lambda h: b"\x89PNG")
    sa.append(path, TABLE, BUCKET, dynamodb=res, s3=s3, capture=lambda h: b"\x89PNG")
    assert repo.get("switch", consistent=True)["currentVersion"] == 2


@mock_aws
def test_local_capture_failure_is_a_warning_not_an_error(capsys):
    import slidecast_append as sa
    res = boto3.resource("dynamodb", region_name="us-east-1")
    s3 = boto3.client("s3", region_name="us-east-1")
    _mk(res, s3)
    repo = DeckRepo(TABLE, res)

    def boom(_h):
        raise RuntimeError("no browser")

    deck_id, n = sa.append(_write("nocap.html", b"<html>x</html>"), TABLE, BUCKET,
                           dynamodb=res, s3=s3, capture=boom)
    assert (deck_id, n) == ("nocap", 1)
    assert "local thumbnail failed" in capsys.readouterr().err
    assert repo.get("nocap")["currentVersion"] == 1


@mock_aws
def test_new_group_and_group_flag_accept_korean_names():
    import slidecast_append as sa
    res = boto3.resource("dynamodb", region_name="us-east-1")
    s3 = boto3.client("s3", region_name="us-east-1")
    _mk(res, s3)
    repo = DeckRepo(TABLE, res)
    g1 = sa.new_group("대학원", TABLE, dynamodb=res)
    g2 = sa.new_group("회의록", TABLE, dynamodb=res)
    assert g1 != g2 and g1.startswith("group-")
    # --group by name reuses the existing group instead of creating "deck".
    sa.append(_write("grad.html", b"<html>x</html>"), TABLE, BUCKET, dynamodb=res, s3=s3,
              capture=lambda h: b"\x89PNG", group="대학원")
    assert repo.get("grad")["group"] == g1
    # a new name through --group creates its own group
    sa.append(_write("edu.html", b"<html>y</html>"), TABLE, BUCKET, dynamodb=res, s3=s3,
              capture=lambda h: b"\x89PNG", group="교육 자료")
    edu = repo.get("edu")["group"]
    assert edu not in (g1, g2) and repo.find_group_by_name("교육 자료")["groupId"] == edu
