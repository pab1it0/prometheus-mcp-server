"""Tests for multi-cluster Prometheus support."""

import os
from unittest.mock import MagicMock, patch

import pytest
import requests
from fastmcp import Client

from prometheus_mcp_server import server
from prometheus_mcp_server.server import (
    PrometheusConfig,
    clear_metrics_cache,
    get_cached_metrics,
    list_available_clusters,
    load_cluster_configs,
    make_prometheus_request,
    mcp,
    resolve_cluster_config,
)


@pytest.fixture
def multi_cluster_setup():
    """Configure a primary (prod) cluster and a secondary (tools) cluster."""
    orig_url = server.config.url
    orig_user = server.config.username
    orig_pass = server.config.password
    orig_token = server.config.token
    orig_ssl = server.config.url_ssl_verify
    orig_links = server.config.disable_prometheus_links
    orig_clusters = dict(server.cluster_configs)

    server.config.url = "https://prod-prom.example.com"
    server.config.username = "prod-user"
    server.config.password = "prod-pass"
    server.config.token = ""
    server.config.url_ssl_verify = True
    server.config.disable_prometheus_links = False
    server.cluster_configs.clear()
    server.cluster_configs["tools"] = PrometheusConfig(
        url="http://tools-vm.example.com/c31",
        url_ssl_verify=False,
        disable_prometheus_links=False,
        username="tools-user",
        password="tools-pass",
        request_timeout=20,
    )
    clear_metrics_cache()

    yield

    server.config.url = orig_url
    server.config.username = orig_user
    server.config.password = orig_pass
    server.config.token = orig_token
    server.config.url_ssl_verify = orig_ssl
    server.config.disable_prometheus_links = orig_links
    server.cluster_configs.clear()
    server.cluster_configs.update(orig_clusters)
    clear_metrics_cache()


def test_load_cluster_configs_from_env(monkeypatch):
    """Discover extra clusters from PROMETHEUS_CLUSTER_<NAME>_* env vars."""
    base = PrometheusConfig(
        url="https://prod.example.com",
        url_ssl_verify=False,
        disable_prometheus_links=True,
        request_timeout=15,
    )
    monkeypatch.setenv("PROMETHEUS_CLUSTER_TOOLS_URL", "http://tools.example.com/c31")
    monkeypatch.setenv("PROMETHEUS_CLUSTER_TOOLS_USERNAME", "tuser")
    monkeypatch.setenv("PROMETHEUS_CLUSTER_TOOLS_PASSWORD", "tpass")
    monkeypatch.setenv("PROMETHEUS_CLUSTER_STAGE_URL", "https://stage.example.com")
    monkeypatch.setenv("PROMETHEUS_CLUSTER_STAGE_TOKEN", "stoken")
    monkeypatch.setenv("PROMETHEUS_CLUSTER_STAGE_REQUEST_TIMEOUT", "45")
    monkeypatch.setenv("PROMETHEUS_CLUSTER_STAGE_URL_SSL_VERIFY", "true")

    clusters = load_cluster_configs(base)

    assert set(clusters.keys()) == {"tools", "stage"}
    assert clusters["tools"].url == "http://tools.example.com/c31"
    assert clusters["tools"].username == "tuser"
    assert clusters["tools"].password == "tpass"
    assert clusters["tools"].url_ssl_verify is False
    assert clusters["tools"].disable_prometheus_links is True
    assert clusters["tools"].request_timeout == 15

    assert clusters["stage"].url == "https://stage.example.com"
    assert clusters["stage"].token == "stoken"
    assert clusters["stage"].url_ssl_verify is True
    assert clusters["stage"].request_timeout == 45


def test_resolve_cluster_config(multi_cluster_setup):
    """Resolve default, explicit prod, tools (case-insensitive), and reject unknown."""
    assert list_available_clusters() == ["prod", "tools"]
    assert resolve_cluster_config(None).url == "https://prod-prom.example.com"
    assert resolve_cluster_config("").url == "https://prod-prom.example.com"
    assert resolve_cluster_config("prod").url == "https://prod-prom.example.com"
    assert resolve_cluster_config("tools").url == "http://tools-vm.example.com/c31"
    assert resolve_cluster_config("TOOLS").url == "http://tools-vm.example.com/c31"

    with pytest.raises(ValueError, match="Unknown cluster 'staging'.*prod, tools"):
        resolve_cluster_config("staging")


@patch("prometheus_mcp_server.server.requests.get")
def test_make_prometheus_request_routes_by_cluster(mock_get, multi_cluster_setup):
    """Requests hit the selected cluster's URL, credentials, SSL verify, and timeout."""
    mock_resp = MagicMock()
    mock_resp.raise_for_status = MagicMock()
    mock_resp.json.return_value = {"status": "success", "data": {"resultType": "vector", "result": []}}
    mock_get.return_value = mock_resp

    make_prometheus_request("query", params={"query": "up"}, cluster="tools")

    mock_get.assert_called_once()
    call_args, call_kwargs = mock_get.call_args
    assert call_args[0] == "http://tools-vm.example.com/c31/api/v1/query"
    assert isinstance(call_kwargs["auth"], requests.auth.HTTPBasicAuth)
    assert call_kwargs["auth"].username == "tools-user"
    assert call_kwargs["auth"].password == "tools-pass"
    assert call_kwargs["verify"] is False
    assert call_kwargs["timeout"] == 20


@patch("prometheus_mcp_server.server.make_prometheus_request")
def test_cached_metrics_isolated_per_cluster(mock_req, multi_cluster_setup):
    """Metrics caches for prod and tools do not collide."""
    mock_req.side_effect = lambda ep, cluster=None: (
        ["tools_metric"] if cluster == "tools" else ["prod_metric"]
    )

    assert get_cached_metrics() == ["prod_metric"]
    assert get_cached_metrics(cluster="tools") == ["tools_metric"]
    assert get_cached_metrics() == ["prod_metric"]
    assert get_cached_metrics(cluster="tools") == ["tools_metric"]
    assert mock_req.call_count == 2

    clear_metrics_cache(cluster="tools")
    assert get_cached_metrics() == ["prod_metric"]
    assert mock_req.call_count == 2
    assert get_cached_metrics(cluster="tools") == ["tools_metric"]
    assert mock_req.call_count == 3


@pytest.mark.asyncio
@patch("prometheus_mcp_server.server.make_prometheus_request")
async def test_mcp_tools_cluster_routing(mock_req, multi_cluster_setup):
    """All MCP tools accept cluster='tools' and forward it cleanly."""
    async with Client(mcp) as client:
        mock_req.return_value = {"resultType": "vector", "result": []}
        res = await client.call_tool("execute_query", {"query": "up", "cluster": "tools"})
        mock_req.assert_called_with("query", params={"query": "up"}, cluster="tools")
        assert res.data["links"][0]["href"].startswith("http://tools-vm.example.com/c31/graph?")

        mock_req.return_value = {"resultType": "matrix", "result": []}
        res = await client.call_tool(
            "execute_range_query",
            {"query": "up", "start": "1", "end": "2", "step": "1m", "cluster": "tools"},
        )
        mock_req.assert_called_with(
            "query_range",
            params={"query": "up", "start": "1", "end": "2", "step": "1m"},
            cluster="tools",
        )
        assert res.data["links"][0]["href"].startswith("http://tools-vm.example.com/c31/graph?")

        mock_req.return_value = ["gerrit_up"]
        res = await client.call_tool("list_metrics", {"cluster": "tools"})
        assert res.data["metrics"] == ["gerrit_up"]

        mock_req.return_value = {"gerrit_up": [{"type": "gauge", "help": "Gerrit up"}]}
        res = await client.call_tool("get_metric_metadata", {"metric": "gerrit_up", "cluster": "tools"})
        mock_req.assert_called_with("metadata", params={"metric": "gerrit_up"}, cluster="tools")
        assert len(res.data) == 1

        mock_req.return_value = {"activeTargets": [{"job": "gerrit"}], "droppedTargets": []}
        res = await client.call_tool("get_targets", {"cluster": "tools"})
        mock_req.assert_called_with("targets", cluster="tools")
        assert res.data["activeTargets"] == [{"job": "gerrit"}]


@pytest.mark.asyncio
@patch("prometheus_mcp_server.server.make_prometheus_request")
async def test_health_check_multi_cluster(mock_req, multi_cluster_setup):
    """health_check reports default + extra clusters and degrades if one fails."""
    mock_req.return_value = {"resultType": "vector", "result": []}

    async with Client(mcp) as client:
        res = await client.call_tool("health_check", {})
        assert res.data["status"] == "healthy"
        assert res.data["default_cluster"] == "prod"
        assert res.data["available_clusters"] == ["prod", "tools"]
        assert res.data["clusters"]["tools"]["connectivity"] == "healthy"

        # Single-cluster health check
        res_tools = await client.call_tool("health_check", {"cluster": "tools"})
        assert res_tools.data["status"] == "healthy"
        assert res_tools.data["cluster"] == "tools"
        assert res_tools.data["prometheus_url"] == "http://tools-vm.example.com/c31"

        # Degraded when extra cluster fails
        def fail_tools(ep, params=None, cluster=None):
            if cluster == "tools":
                raise requests.ConnectionError("tools down")
            return {"resultType": "vector", "result": []}

        mock_req.side_effect = fail_tools
        res_deg = await client.call_tool("health_check", {})
        assert res_deg.data["status"] == "degraded"
        assert res_deg.data["clusters"]["tools"]["connectivity"] == "unhealthy"
