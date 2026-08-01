import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lambdas", "api"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "shared"))
import boto3, pytest
from types import SimpleNamespace
from moto import mock_aws
from ddb import DeckRepo
import deck_model as dm

TABLE = "SlideDecks"
def _make(res):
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
            {"IndexName": "byUpdatedAt", "KeySchema": [
                {"AttributeName": "status", "KeyType": "HASH"},
                {"AttributeName": "updatedAt", "KeyType": "RANGE"}],
             "Projection": {"ProjectionType": "ALL"}},
            {"IndexName": "byAlias", "KeySchema": [
                {"AttributeName": "alias", "KeyType": "HASH"}],
             "Projection": {"ProjectionType": "ALL"}},
        ],
        BillingMode="PAY_PER_REQUEST",
    )

@mock_aws
def test_increment_and_get_views():
    res = boto3.resource("dynamodb", region_name="us-east-1"); _make(res)
    repo = DeckRepo(TABLE, res)
    repo.reserve_public("tok", "deckA", 1, "2026-07-21T00:00:00Z")
    repo.increment_views("tok", "2026-07-21")
    repo.increment_views("tok", "2026-07-21")
    repo.increment_views("tok", "2026-07-22")
    v = repo.get_views("tok")
    assert v["total"] == 3
    assert v["byDay"]["2026-07-21"] == 2
    assert v["byDay"]["2026-07-22"] == 1

@mock_aws
def test_get_views_empty():
    res = boto3.resource("dynamodb", region_name="us-east-1"); _make(res)
    repo = DeckRepo(TABLE, res)
    repo.reserve_public("tok", "deckA", 1, "t")
    v = repo.get_views("tok")
    assert v["total"] == 0 and v["byDay"] == {}


def _repo_with_batch_client(client):
    table = SimpleNamespace(name=TABLE)
    resource = SimpleNamespace(
        Table=lambda _name: table,
        batch_get_item=client.batch_get_item,
    )
    return DeckRepo(TABLE, resource)


def test_batch_get_views_chunks_requests_at_100_keys():
    class Client:
        def __init__(self):
            self.key_counts = []

        def batch_get_item(self, RequestItems):
            self.key_counts.append(len(RequestItems[TABLE]["Keys"]))
            return {"Responses": {TABLE: []}, "UnprocessedKeys": {}}

    client = Client()
    tokens = [f"tok-{i}" for i in range(205)]

    assert _repo_with_batch_client(client).batch_get_views(tokens) == {
        token: 0 for token in tokens
    }
    assert client.key_counts == [100, 100, 5]


def test_batch_get_views_retries_unprocessed_keys_once():
    class Client:
        def __init__(self):
            self.calls = 0

        def batch_get_item(self, RequestItems):
            self.calls += 1
            keys = RequestItems[TABLE]["Keys"]
            if self.calls == 1:
                return {
                    "Responses": {
                        TABLE: [{"deckId": dm.public_pk("a"), "viewCount": 3}],
                    },
                    "UnprocessedKeys": {TABLE: {"Keys": [keys[1]]}},
                }
            assert keys == [{"deckId": dm.public_pk("b")}]
            return {
                "Responses": {
                    TABLE: [{"deckId": dm.public_pk("b"), "viewCount": 4}],
                },
                "UnprocessedKeys": {},
            }

    client = Client()
    assert _repo_with_batch_client(client).batch_get_views(["a", "b"]) == {
        "a": 3,
        "b": 4,
    }
    assert client.calls == 2
