"""Generate deploy/grafana/dashboards/llm-gateway.json (kept as code so panels are reviewable)."""
import json
from pathlib import Path

DS = {"type": "prometheus", "uid": "prometheus"}


def panel(pid, title, exprs, x, y, w=12, h=8, unit="short", kind="timeseries", legend="{{label}}"):
    return {"id": pid, "type": kind, "title": title, "datasource": DS,
            "gridPos": {"x": x, "y": y, "w": w, "h": h},
            "fieldConfig": {"defaults": {"unit": unit}, "overrides": []},
            "options": {"legend": {"displayMode": "table", "placement": "right"}} if kind == "timeseries" else {},
            "targets": [{"refId": chr(65 + i), "datasource": DS, "expr": e, "legendFormat": l}
                        for i, (e, l) in enumerate(exprs)]}


panels = [
    panel(1, "Requests / s by status", [('sum by (status) (rate(gateway_requests_total[1m]))', "{{status}}")], 0, 0, unit="reqps"),
    panel(2, "Latency by route (p50 / p95)", [
        ('histogram_quantile(0.5, sum by (le, route) (rate(gateway_request_latency_seconds_bucket[5m])))', "p50 {{route}}"),
        ('histogram_quantile(0.95, sum by (le, route) (rate(gateway_request_latency_seconds_bucket[5m])))', "p95 {{route}}")],
        12, 0, unit="s"),
    panel(3, "Upstream attempts / s by outcome", [
        ('sum by (provider, outcome) (rate(gateway_upstream_attempts_total[1m]))', "{{provider}} {{outcome}}")], 0, 8, unit="reqps"),
    panel(4, "Fallbacks / s (served by a non-primary target)", [
        ('sum by (route, served_by) (rate(gateway_fallbacks_total[1m]))', "{{route}} -> {{served_by}}")], 12, 8, unit="reqps"),
    panel(5, "Circuit state (0 closed, 1 half-open, 2 open)", [('gateway_circuit_state', "{{target}}")], 0, 16, unit="none"),
    panel(6, "Upstream latency p95 by provider", [
        ('histogram_quantile(0.95, sum by (le, provider) (rate(gateway_upstream_latency_seconds_bucket[5m])))', "{{provider}}")],
        12, 16, unit="s"),
    panel(7, "Spend this month vs budget (USD)", [
        ('gateway_budget_spent_usd', "spent {{team}}"), ('gateway_budget_limit_usd', "budget {{team}}")], 0, 24,
        unit="currencyUSD", kind="bargauge"),
    panel(8, "Tokens / min by team and provider", [
        ('sum by (team, provider) (rate(gateway_tokens_total[5m])) * 60', "{{team}} via {{provider}}")], 12, 24),
    panel(9, "Cost / hour by team (USD)", [('sum by (team) (rate(gateway_cost_usd_total[15m])) * 3600', "{{team}}")],
          0, 32, unit="currencyUSD"),
    panel(10, "Rate-limited and budget-blocked requests / min", [
        ('sum by (team, status) (rate(gateway_requests_total{status=~"rate_limited|budget_exceeded"}[5m])) * 60',
         "{{team}} {{status}}")], 12, 32),
]
dash = {"uid": "llm-gateway", "title": "LLM Gateway", "schemaVersion": 39, "version": 1, "refresh": "10s",
        "time": {"from": "now-30m", "to": "now"}, "tags": ["llm", "gateway"], "panels": panels}
out = Path(__file__).resolve().parents[1] / "deploy" / "grafana" / "dashboards" / "llm-gateway.json"
out.write_text(json.dumps(dash, indent=2))
print(f"wrote {out.name}: {len(panels)} panels")
