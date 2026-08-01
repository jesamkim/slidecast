"""Infra guards for the private-asset hardening (2026-08-01):

1. CloudFront function blocks /slides|/thumbnails|/pdfs (auth bypass fix)
2. ThumbFn IAM is least-privilege (no bucket-wide write, no table scan/delete)
3. /play route exists behind the JWT authorizer
"""
import json
import os
import sys

import aws_cdk as cdk
from aws_cdk.assertions import Template, Match

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "infra"))


def _t():
    from slidecast.slidecast_stack import SlidecastStack
    app = cdk.App()
    stack = SlidecastStack(app, "T")
    return Template.from_stack(stack)


def test_cf_function_forbids_private_prefixes():
    t = _t()
    fns = t.find_resources("AWS::CloudFront::Function")
    code = " ".join(f["Properties"]["FunctionCode"] for f in fns.values())
    for prefix in ("/slides/", "/thumbnails/", "/pdfs/"):
        assert prefix in code, f"CF function must block {prefix}"
    assert "403" in code


def test_thumb_fn_has_no_bucket_wide_or_destructive_grants():
    t = _t()
    policies = t.find_resources("AWS::IAM::Policy")
    # Locate the policy attached to the ThumbFn role.
    thumb_stmts = []
    for p in policies.values():
        roles = json.dumps(p["Properties"].get("Roles", []))
        if "ThumbFn" in roles:
            thumb_stmts += p["Properties"]["PolicyDocument"]["Statement"]
    assert thumb_stmts, "ThumbFn policy not found"
    blob = json.dumps(thumb_stmts)
    # Destructive / broad actions must be absent.
    for bad in ("dynamodb:DeleteItem", "dynamodb:PutItem", "dynamodb:Scan", "s3:PutObjectAcl"):
        assert bad not in blob, f"ThumbFn must not have {bad}"
    # Writes/deletes must be prefix-scoped to derived artifacts, never
    # bucket-wide and never on slides/*.
    for stmt in thumb_stmts:
        actions = stmt["Action"] if isinstance(stmt["Action"], list) else [stmt["Action"]]
        if any(a.startswith(("s3:PutObject", "s3:DeleteObject")) for a in actions):
            res_blob = json.dumps(stmt["Resource"])
            assert "thumbnails/*" in res_blob or "pdfs/*" in res_blob, (
                "ThumbFn writes/deletes must be scoped to thumbnails/* or pdfs/*"
            )
            assert "slides/*" not in res_blob


def test_play_route_registered():
    t = _t()
    routes = t.find_resources("AWS::ApiGatewayV2::Route")
    keys = [r["Properties"]["RouteKey"] for r in routes.values()]
    assert any("/api/decks/{id}/play" in k for k in keys)
