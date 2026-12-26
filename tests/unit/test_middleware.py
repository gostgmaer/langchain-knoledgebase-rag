"""Rate-limit identity, request metrics and request ids, each on a minimal app."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, Request

from packages.api.middleware import register_middlewares
from packages.api.middleware.authentication import AuthenticationMiddleware
from packages.api.middleware.metrics import UNMATCHED_ROUTE, MetricsMiddleware, metrics_store
from packages.api.middleware.rate_limit import RateLimitMiddleware, settings
from packages.api.middleware.request_id import RequestIdMiddleware


def _request(user=None, tenant_header=None):
    return SimpleNamespace(
        state=SimpleNamespace(current_user=user),
        headers={"X-Tenant-ID": tenant_header} if tenant_header else {},
        client=SimpleNamespace(host="203.0.113.9"),
    )


def test_the_verified_tenant_is_limited_whatever_the_header_claims(monkeypatch):
    monkeypatch.setattr(settings.api, "auth_required", True)
    user = SimpleNamespace(tenant_id=uuid4())

    assert RateLimitMiddleware._bucket_key(_request(user, tenant_header="someone-else")) == str(user.tenant_id)


def test_an_unverified_caller_cannot_choose_its_bucket_when_auth_is_required(monkeypatch):
    monkeypatch.setattr(settings.api, "auth_required", True)
    assert RateLimitMiddleware._bucket_key(_request(tenant_header="victim")) == "203.0.113.9"


def test_development_mode_still_goes_by_the_header(monkeypatch):
    monkeypatch.setattr(settings.api, "auth_required", False)
    assert RateLimitMiddleware._bucket_key(_request(tenant_header="dev")) == "dev"


def test_rate_limiting_runs_after_authentication():
    app = FastAPI()
    register_middlewares(app)
    order = [m.cls for m in app.user_middleware]  # outermost first

    assert order.index(AuthenticationMiddleware) < order.index(RateLimitMiddleware)


@pytest.fixture
async def http():
    app = FastAPI()
    app.add_middleware(MetricsMiddleware)
    app.add_middleware(RequestIdMiddleware)

    @app.get("/items/{item_id}")
    async def item(item_id: str, request: Request):
        if item_id == "broken":
            raise RuntimeError("boom")
        return {"request_id": request.state.request_id}

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


@pytest.mark.asyncio
async def test_unknown_paths_share_one_metrics_label(http):
    for _ in range(3):
        assert (await http.get(f"/scan/{uuid4()}")).status_code == 404

    assert not any(route.startswith("/scan") for route in metrics_store.request_count)
    assert metrics_store.request_count[UNMATCHED_ROUTE] >= 3


@pytest.mark.asyncio
async def test_requests_are_counted_by_route_template_including_crashes(http):
    before, errors = metrics_store.request_count["/items/{item_id}"], metrics_store.status_count[500]

    assert (await http.get("/items/1")).status_code == 200
    assert (await http.get("/items/broken")).status_code == 500

    assert metrics_store.request_count["/items/{item_id}"] == before + 2
    assert metrics_store.status_count[500] == errors + 1


@pytest.mark.asyncio
async def test_only_a_plain_short_request_id_is_accepted(http):
    kept = await http.get("/items/1", headers={"X-Request-ID": "trace-1.a_b:c"})
    assert kept.json()["request_id"] == kept.headers["X-Request-ID"] == "trace-1.a_b:c"

    for bad in ("x" * 65, "has spaces", ""):
        replaced = await http.get("/items/1", headers={"X-Request-ID": bad})
        assert replaced.headers["X-Request-ID"] != bad
        assert len(replaced.headers["X-Request-ID"]) == 36
