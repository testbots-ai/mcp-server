"""
Contract tests for the Prometheus /metrics endpoint and the counters feeding it. Like
test_public_endpoints.py, nothing here calls out to AHQ.
"""

import types

import pytest
from prometheus_client import REGISTRY
from starlette.testclient import TestClient

from src.hosted.audit import audit_log
from src.hosted.metrics import AUTH_EVENTS, TOOL_CALLS
from src.http_server import create_app


def _cfg():
    return types.SimpleNamespace(
        ahq_base_url="https://api-dev.automationhq.ai",
        ahq_mcp_public_base_url="",
        ahq_mcp_auth_secret="test-secret",
        ahq_mcp_extra_redirect_uris="",
        ahq_mcp_max_body_bytes=2_000_000,
    )


@pytest.fixture
def client():
    with TestClient(create_app(_cfg())) as c:
        yield c


def test_metrics_endpoint_serves_prometheus_text_without_auth(client):
    resp = client.get("/metrics")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain")
    body = resp.text
    for name in (
        "mcp_tool_calls_total",
        "mcp_tool_call_duration_seconds",
        "mcp_auth_events_total",
        "mcp_rate_limit_rejections_total",
        "mcp_active_requests",
        "mcp_upstream_requests_total",
    ):
        assert f"# TYPE {name}" in body


def _value(name, labels):
    return REGISTRY.get_sample_value(name, labels) or 0.0


def test_auth_audit_events_increment_auth_counter():
    before = _value("mcp_auth_events_total", {"event": "auth.consent_fail"})
    audit_log("auth.consent_fail", reason="bad_credentials")
    assert _value("mcp_auth_events_total", {"event": "auth.consent_fail"}) == before + 1


def test_non_auth_audit_events_do_not_touch_auth_counter():
    before = _value("mcp_auth_events_total", {"event": "tool_call"})
    audit_log("tool_call", tool="x", ok=True)
    assert _value("mcp_auth_events_total", {"event": "tool_call"}) == before


def test_metrics_never_label_with_org_or_project():
    for metric in (TOOL_CALLS, AUTH_EVENTS):
        assert not {"org", "project", "arguments"} & set(metric._labelnames)
