"""
Prometheus metrics for the hosted server, scraped from /metrics (cluster-internal only).

Label discipline: only low-cardinality values (tool name, ok/error, event name). Never org ids,
project ids, tool arguments or tokens — high-cardinality labels blow up Prometheus memory and
arguments routinely contain credentials (same rule as audit_log).
"""
from prometheus_client import Counter, Gauge, Histogram

TOOL_CALLS = Counter(
    "mcp_tool_calls_total", "MCP tool calls handled, by tool and outcome.", ["tool", "status"]
)
TOOL_DURATION = Histogram(
    "mcp_tool_call_duration_seconds", "MCP tool call duration in seconds.", ["tool"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300),
)
AUTH_EVENTS = Counter(
    "mcp_auth_events_total", "Auth/consent events (mirrors the audit log's auth.* lines).", ["event"]
)
RATE_LIMIT_REJECTIONS = Counter(
    "mcp_rate_limit_rejections_total", "Tool calls rejected by the per-org rate limiter."
)
ACTIVE_REQUESTS = Gauge(
    "mcp_active_requests", "Tool calls currently in flight."
)
UPSTREAM_REQUESTS = Counter(
    "mcp_upstream_requests_total",
    "Requests to the AHQ gateway, by method and status class (2xx/4xx/5xx/error).",
    ["method", "status"],
)
UPSTREAM_DURATION = Histogram(
    "mcp_upstream_request_duration_seconds", "AHQ gateway request duration in seconds.",
    ["method"], buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30),
)
