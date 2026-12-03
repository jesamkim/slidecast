import re
import secrets
from typing import Optional
import boto3
from boto3.dynamodb.conditions import Key, Attr
from botocore.exceptions import ClientError

import deck_model as dm


class DeckRepo:
    def __init__(self, table_name: str, dynamodb_resource=None):
        res = dynamodb_resource or boto3.resource("dynamodb")
        self._dynamodb = res
        self._table = res.Table(table_name)

    def put(self, item: dict) -> None:
        clean = {k: v for k, v in item.items() if v is not None}
        self._table.put_item(Item=clean)

    def get(self, deck_id: str, consistent: bool = False) -> Optional[dict]:
        resp = self._table.get_item(Key={"deckId": deck_id}, ConsistentRead=consistent)
        return resp.get("Item")

    def update_version_fields(self, deck_id: str, n: int, fields: dict, now_iso: str) -> bool:
        """Atomically set fields on versions[i] where versions[i].n == n.

        Concurrent writers (thumbnail vs pdf step, or two S3 events for
        different versions of the same deck) each touch only their own
        fields, so no read-modify-write of the whole item and no lost
        updates. The list index is found from a read, but the condition
        expression re-checks that versions[i].n is still n at write time,
        so a concurrent versions-list mutation fails the write instead of
        corrupting a neighboring version. Returns False when the deck or
        version does not exist (or the index moved); callers retry or fall
        back.
        """
        for _ in range(3):
            # Strongly consistent read: an eventual read can miss the
            # pending version the API just wrote and misreport "absent".
            item = self.get(deck_id, consistent=True)
            if not item:
                return False
            idx = next((i for i, v in enumerate(item.get("versions", [])) if v["n"] == n), None)
            if idx is None:
                return False
            sets = [f"versions[{idx}].#f{k} = :v{k}" for k in range(len(fields))]
            names = {f"#f{k}": name for k, name in enumerate(fields)}
            values = {f":v{k}": value for k, value in enumerate(fields.values())}
            values[":n"] = n
            values[":now"] = now_iso
            try:
                self._table.update_item(
                    Key={"deckId": deck_id},
                    UpdateExpression="SET " + ", ".join(sets) + ", updatedAt = :now",
                    ConditionExpression=f"versions[{idx}].n = :n",
                    ExpressionAttributeNames=names,
                    ExpressionAttributeValues=values,
                )
                return True
            except ClientError as e:
                if e.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                    raise
                # index moved under us (concurrent versions mutation): re-read and retry
        return False

    def create_deck(self, item: dict) -> bool:
        """Conditional create: refuses to overwrite an existing deck, so two
        concurrent first-uploads of the same slug can't clobber each other.
        Returns False when the deck already exists (caller falls back to the
        existing-deck append path).
        """
        clean = {k: v for k, v in item.items() if v is not None}
        try:
            self._table.put_item(
                Item=clean,
                ConditionExpression="attribute_not_exists(deckId)",
            )
            return True
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise

    def update_deck_attrs(self, deck_id: str, fields: dict, now_iso: str,
                          expect: Optional[dict] = None) -> bool:
        """Atomically SET (or REMOVE, when the value is None) top-level deck
        attributes. Replaces read-modify-write put() for simple mutations so
        a stale full-item write can never clobber fields another writer (the
        thumbnail renderer) just set. `expect` adds equality guards (value
        None => attribute must be absent), e.g. {"publicToken": None} makes
        a share install lose cleanly to a concurrent share instead of
        leaking the earlier token. Returns False if the deck is gone or a
        guard fails.
        """
        sets, removes = ["updatedAt = :now"], []
        names, values = {}, {":now": now_iso}
        for k, (name, value) in enumerate(fields.items()):
            names[f"#a{k}"] = name
            if value is None:
                removes.append(f"#a{k}")
            else:
                sets.append(f"#a{k} = :v{k}")
                values[f":v{k}"] = value
        expr = "SET " + ", ".join(sets)
        if removes:
            expr += " REMOVE " + ", ".join(removes)
        conds = ["attribute_exists(deckId)"]
        for k, (name, value) in enumerate((expect or {}).items()):
            names[f"#e{k}"] = name
            if value is None:
                conds.append(f"attribute_not_exists(#e{k})")
            else:
                conds.append(f"#e{k} = :e{k}")
                values[f":e{k}"] = value
        try:
            self._table.update_item(
                Key={"deckId": deck_id},
                UpdateExpression=expr,
                ConditionExpression=" AND ".join(conds),
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=values,
            )
            return True
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise

    def append_pending_version(self, deck_id: str, n: int, now_iso: str) -> bool:
        """Atomically append the pending version record and advance
        currentVersion. The currentVersion < :n condition makes the append
        idempotent against double-submits and keeps concurrent uploads from
        both claiming the same n. Returns False when the deck is gone or n
        is no longer ahead of currentVersion.
        """
        record = {"n": n, "createdAt": now_iso, "thumbnailKey": None,
                  "sizeBytes": None, "slideCount": None, "pdfKey": None}
        try:
            self._table.update_item(
                Key={"deckId": deck_id},
                UpdateExpression=(
                    "SET versions = list_append(versions, :rec), "
                    "currentVersion = :n, updatedAt = :now"
                ),
                ConditionExpression="attribute_exists(deckId) AND currentVersion < :n",
                ExpressionAttributeValues={":rec": [record], ":n": n, ":now": now_iso},
            )
            return True
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise

    def list_by_status(self, status: str) -> list:
        items = []
        kwargs = {
            "IndexName": "byUpdatedAt",
            "KeyConditionExpression": Key("status").eq(status),
            "ScanIndexForward": False,
        }
        while True:
            resp = self._table.query(**kwargs)
            items.extend(resp.get("Items", []))
            lek = resp.get("LastEvaluatedKey")
            if not lek:
                break
            kwargs["ExclusiveStartKey"] = lek
        return items

    def delete(self, deck_id: str) -> None:
        self._table.delete_item(Key={"deckId": deck_id})

    def query_by_alias(self, alias: str):
        resp = self._table.query(
            IndexName="byAlias",
            KeyConditionExpression=Key("alias").eq(alias),
        )
        items = resp.get("Items", [])
        return items[0] if items else None

    def list_groups(self) -> list:
        items = []
        kwargs = {"FilterExpression": Attr("type").eq("group")}
        while True:
            resp = self._table.scan(**kwargs)
            items.extend(resp.get("Items", []))
            lek = resp.get("LastEvaluatedKey")
            if not lek:
                break
            kwargs["ExclusiveStartKey"] = lek
        return items

    def find_group_by_name(self, name: str) -> Optional[dict]:
        """Group whose display name matches `name` (trimmed, case-insensitive)."""
        key = name.strip().casefold()
        return next((g for g in self.list_groups()
                     if str(g.get("name", "")).strip().casefold() == key), None)

    def create_group(self, name: str, now_iso: str) -> Optional[dict]:
        """Create a group named `name`; None if a group with that name exists.

        Uniqueness is by display name. The id is a readable ASCII slug of
        the name when it is free ("Marketing Team" -> "marketing-team"), and
        otherwise (non-Latin names such as Korean, which slug to nothing, or
        a slug already taken) the slug or "group" plus a random suffix. The
        put is conditional, so concurrent creates never overwrite a group.
        """
        name = name.strip()
        if self.find_group_by_name(name) is not None:
            return None
        base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40].strip("-")
        candidates = ([base] if base else []) + [
            f"{base or 'group'}-{secrets.token_hex(3)}" for _ in range(5)]
        for gid in candidates:
            item = dm.new_group_item(gid, name, now_iso)
            if self.create_deck(item):
                return item
        raise RuntimeError(f"could not allocate a group id for {name!r}")

    def reserve_alias(self, alias: str, deck_id: str, now_iso: str) -> bool:
        """Atomic uniqueness gate: conditional PutItem of the ALIAS#{alias}
        reservation. Returns True if this call won the reservation, False
        if the alias is already reserved.
        """
        item = dm.new_alias_reservation(alias, deck_id, now_iso)
        try:
            self._table.put_item(
                Item=item,
                ConditionExpression="attribute_not_exists(deckId)",
            )
            return True
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise

    def release_alias(self, alias: str) -> None:
        """Idempotent release of an alias reservation."""
        self._table.delete_item(Key={"deckId": dm.alias_pk(alias)})

    def reserve_public(self, token: str, deck_id: str, public_version: int, now_iso: str) -> bool:
        """Atomic uniqueness gate: conditional PutItem of the PUBLIC#{token}
        reservation. Returns True if this call won the reservation, False if
        the token is already reserved.
        """
        item = dm.new_public_reservation(token, deck_id, public_version, now_iso)
        try:
            self._table.put_item(
                Item=item,
                ConditionExpression="attribute_not_exists(deckId)",
            )
            return True
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise

    def set_public_version(self, token: str, public_version: int) -> None:
        """Update ONLY publicVersion on an existing PUBLIC#{token} item.
        Preserves viewCount/viewsByDay so republish (same token, new content
        version) does not reset accumulated view counters. Re-share is a
        separate flow: unshare deletes the reservation, then share creates a
        fresh one with counters starting at 0.
        """
        self._table.update_item(
            Key={"deckId": dm.public_pk(token)},
            UpdateExpression="SET publicVersion = :v",
            ExpressionAttributeValues={":v": public_version},
        )

    def release_public(self, token: str) -> None:
        """Idempotent release of a public token reservation."""
        self.delete(dm.public_pk(token))

    def increment_views(self, token: str, day: str) -> None:
        """Atomically bump total view count and the per-day bucket on the
        PUBLIC#{token} reservation item.

        This uses TWO UpdateItems on purpose. DynamoDB rejects `ADD` on a
        nested map path (e.g. `viewsByDay.#d`) when the parent map does not
        yet exist. So we:
          1) SET viewsByDay = if_not_exists(viewsByDay, :empty) and ADD to
             the top-level viewCount in one atomic call, ensuring the map
             exists after this step.
          2) ADD viewsByDay.#d :one now that the map is guaranteed present.
        Each call is atomic; both are monotonic increments, so total and
        per-day counters can never destructively diverge.
        """
        pk = dm.public_pk(token)
        self._table.update_item(
            Key={"deckId": pk},
            UpdateExpression=(
                "SET viewsByDay = if_not_exists(viewsByDay, :empty) "
                "ADD viewCount :one"
            ),
            ExpressionAttributeValues={":empty": {}, ":one": 1},
        )
        self._table.update_item(
            Key={"deckId": pk},
            UpdateExpression="ADD viewsByDay.#d :one",
            ExpressionAttributeNames={"#d": day},
            ExpressionAttributeValues={":one": 1},
        )

    def get_views(self, token: str) -> dict:
        """Read total and per-day view counts for a public token.
        Missing item/attributes yield total 0 and empty byDay.
        """
        item = self.get(dm.public_pk(token)) or {}
        raw = item.get("viewsByDay") or {}
        by_day = {k: int(v) for k, v in raw.items()}
        return {"total": int(item.get("viewCount", 0) or 0), "byDay": by_day}

    def batch_get_views(self, tokens: list) -> dict:
        """Read total view counts for public tokens in BatchGetItem chunks."""
        unique_tokens = list(dict.fromkeys(tokens))
        counts = {token: 0 for token in unique_tokens}
        token_by_pk = {dm.public_pk(token): token for token in unique_tokens}
        table_name = self._table.name

        def collect(response: dict) -> None:
            for item in response.get("Responses", {}).get(table_name, []):
                token = token_by_pk.get(item.get("deckId"))
                if token is not None:
                    counts[token] = int(item.get("viewCount", 0) or 0)

        for start in range(0, len(unique_tokens), 100):
            chunk = unique_tokens[start:start + 100]
            request = {
                "Keys": [{"deckId": dm.public_pk(token)} for token in chunk],
                "ProjectionExpression": "deckId, viewCount",
            }
            response = self._dynamodb.batch_get_item(
                RequestItems={table_name: request},
            )
            collect(response)

            unprocessed = response.get("UnprocessedKeys", {}).get(table_name)
            if unprocessed and unprocessed.get("Keys"):
                retry = self._dynamodb.batch_get_item(
                    RequestItems={table_name: unprocessed},
                )
                collect(retry)
                remaining = retry.get("UnprocessedKeys", {}).get(table_name)
                if remaining and remaining.get("Keys"):
                    raise RuntimeError("BatchGetItem left unprocessed view-count keys")

        return counts
