"""Optional SSO gate (signed-cookie requirement) wiring."""
import os
import sys

import aws_cdk as cdk
import pytest
from aws_cdk.assertions import Template

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "infra"))
from slidecast.slidecast_stack import SlidecastStack  # noqa: E402


@pytest.fixture
def gate_dir(tmp_path):
    (tmp_path / "error").mkdir()
    (tmp_path / "js").mkdir()
    (tmp_path / "error" / "403.html").write_text("<html>redirect</html>")
    (tmp_path / "js" / "gate-handler.js").write_text("// handler")
    return tmp_path


def _synth(monkeypatch, gate_dir=None):
    if gate_dir is None:
        monkeypatch.delenv("SLIDECAST_SSO_GATE_DIR", raising=False)
        monkeypatch.delenv("SLIDECAST_SSO_KEY_GROUP_ID", raising=False)
    else:
        monkeypatch.setenv("SLIDECAST_SSO_GATE_DIR", str(gate_dir))
        monkeypatch.setenv("SLIDECAST_SSO_KEY_GROUP_ID", "kg-test-id")
    app = cdk.App()
    stack = SlidecastStack(app, "T", env=cdk.Environment(account="123456789012", region="us-east-1"))
    return Template.from_stack(stack).to_json()


def _distribution_config(template):
    """Config of the main site distribution (excludes the public share viewer)."""
    dists = [
        r for r in template["Resources"].values()
        if r["Type"] == "AWS::CloudFront::Distribution"
        and "public share" not in r["Properties"]["DistributionConfig"].get("Comment", "")
    ]
    assert len(dists) == 1
    return dists[0]["Properties"]["DistributionConfig"]


def test_gate_disabled_by_default(monkeypatch):
    cfg = _distribution_config(_synth(monkeypatch))
    assert "TrustedKeyGroups" not in cfg["DefaultCacheBehavior"]
    assert "CustomErrorResponses" not in cfg
    assert all(b["PathPattern"] != "/js/gate-handler.js" for b in cfg.get("CacheBehaviors", []))


def test_gate_requires_signed_cookies_everywhere(monkeypatch, gate_dir):
    tpl = _synth(monkeypatch, gate_dir)
    cfg = _distribution_config(tpl)
    assert cfg["DefaultCacheBehavior"]["TrustedKeyGroups"] == ["kg-test-id"]
    by_path = {b["PathPattern"]: b for b in cfg["CacheBehaviors"]}
    assert by_path["/api/*"]["TrustedKeyGroups"] == ["kg-test-id"]
    # The redirect script itself must stay reachable without a cookie.
    assert "TrustedKeyGroups" not in by_path["/js/gate-handler.js"]
    assert cfg["CustomErrorResponses"] == [{
        "ErrorCachingMinTTL": 0,
        "ErrorCode": 403,
        "ResponseCode": 403,
        "ResponsePagePath": "/error/403.html",
    }]
    deployments = [r for r in tpl["Resources"].values() if r["Type"] == "Custom::CDKBucketDeployment"]
    assert deployments and deployments[0]["Properties"]["Prune"] is False


def test_custom_domain_attached_only_when_configured(monkeypatch):
    monkeypatch.delenv("SLIDECAST_DOMAIN_NAME", raising=False)
    monkeypatch.delenv("SLIDECAST_CERTIFICATE_ARN", raising=False)
    cfg = _distribution_config(_synth(monkeypatch))
    assert "Aliases" not in cfg

    monkeypatch.setenv("SLIDECAST_DOMAIN_NAME", "slides.example.com")
    monkeypatch.setenv("SLIDECAST_CERTIFICATE_ARN", "arn:aws:acm:us-east-1:123456789012:certificate/abc")
    cfg = _distribution_config(_synth(monkeypatch))
    assert cfg["Aliases"] == ["slides.example.com"]
    assert cfg["ViewerCertificate"]["AcmCertificateArn"].endswith("certificate/abc")


def _public_share_distribution(template):
    dists = [
        r for r in template["Resources"].values()
        if r["Type"] == "AWS::CloudFront::Distribution"
        and "public share" in r["Properties"]["DistributionConfig"].get("Comment", "")
    ]
    return dists[0] if dists else None


def test_public_share_distribution_only_with_gate(monkeypatch, gate_dir):
    assert _public_share_distribution(_synth(monkeypatch)) is None
    monkeypatch.setenv("SLIDECAST_PUBLIC_SHARE_DIST", "0")
    assert _public_share_distribution(_synth(monkeypatch, gate_dir)) is None
    monkeypatch.delenv("SLIDECAST_PUBLIC_SHARE_DIST", raising=False)
    tpl = _synth(monkeypatch, gate_dir)
    dist = _public_share_distribution(tpl)
    assert dist is not None
    cfg = dist["Properties"]["DistributionConfig"]
    # Public by design: no signed-cookie requirement, no custom domain.
    assert "TrustedKeyGroups" not in cfg["DefaultCacheBehavior"]
    assert "Aliases" not in cfg
    # Only the token lookup API is routed; everything else goes through the
    # edge function that refuses non-public paths.
    assert [b["PathPattern"] for b in cfg["CacheBehaviors"]] == ["/api/public/*"]
    fns = [r for r in tpl["Resources"].values() if r["Type"] == "AWS::CloudFront::Function"]
    code = "\n".join(f["Properties"]["FunctionCode"] for f in fns)
    for allowed in ("/public/", "/assets/", "'/p/'"):
        assert allowed in code
    assert "statusCode: 403" in code
