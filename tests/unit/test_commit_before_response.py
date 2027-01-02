"""
When a request's transaction ends. A client must never be told a change succeeded before it is committed (see get_scoped_container).
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.routing import APIRoute

from packages.api.app import app
from packages.api.dependencies import get_scoped_container, request_scoped_session

# Streams while its session is open; ChatService commits explicitly.
_STREAMING = {("/api/v1/chat", "POST")}


def _routes(router):
    for route in router.routes:
        if isinstance(route, APIRoute):
            yield route
        elif hasattr(route, "original_router"):
            yield from _routes(route.original_router)


def _scopes(dependant):
    for dependency in dependant.dependencies:
        if dependency.call is get_scoped_container:
            yield dependency.scope
        yield from _scopes(dependency)


def test_every_route_commits_before_it_responds():
    checked, late = 0, set()
    for route in _routes(app):
        for scope in _scopes(route.dependant):
            checked += 1
            if scope != "function":
                late.update((route.path, method) for method in route.methods)

    assert checked > 80  # the walk really found the app's routes
    assert {(path.removeprefix("/api/v1"), method) for path, method in late} == {
        (path.removeprefix("/api/v1"), method) for path, method in _STREAMING
    }


@pytest.mark.asyncio
async def test_a_failing_route_rolls_back_and_closes_its_session_at_once():
    """dependency-injector's @inject on the generator used to leave this to the garbage collector."""
    events: list[str] = []

    class _Session:
        async def commit(self):
            events.append("commit")

        async def rollback(self):
            events.append("rollback")

        async def close(self):
            events.append("close")

        info: dict = {}

        def in_transaction(self):
            return False

    container = SimpleNamespace(database=SimpleNamespace(session=_Session))
    request = Request({"type": "http", "method": "GET", "path": "/api/v1/agents", "headers": []})

    with pytest.raises(ValueError):
        async with asynccontextmanager(get_scoped_container)(request, container):
            raise ValueError("route failed")

    assert events == ["rollback", "close"]


@pytest.mark.asyncio
async def test_function_scope_commits_before_the_response_starts():
    events: list[str] = []

    class _Session:
        async def commit(self):
            events.append("commit")

        async def rollback(self): ...

        async def close(self): ...

    container = SimpleNamespace(database=SimpleNamespace(session=_Session))

    async def scoped():
        async with request_scoped_session(container):
            yield

    api = FastAPI()

    @api.get("/")
    async def route(_=Depends(scoped, scope="function")):
        return {}

    async def send(message):
        events.append(message["type"])

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    await api(
        {
            "type": "http", "method": "GET", "path": "/", "raw_path": b"/", "query_string": b"", "headers": [],
            "http_version": "1.1", "scheme": "http", "server": ("test", 80), "client": ("test", 1),
        },
        receive,
        send,
    )

    assert events[:2] == ["commit", "http.response.start"]
