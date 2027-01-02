"""Row-level security covers every table of a tenant, and each request's session names its tenant."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import Request
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session

from packages.api.dependencies import get_scoped_container
from packages.domain import models  # noqa: F401 - registers every model
from packages.infrastructure.database.base import Base
from packages.infrastructure.database.session import _TENANT_KEY
from packages.infrastructure.database.upgrades import RLS_CHILD_TABLES, RLS_TABLES

# feature_flags: a row without a tenant is a global default. The other two belong to the platform.
WITHOUT_POLICY = {"feature_flags", "model_profiles", "platform_settings"}


def test_every_table_is_covered_or_deliberately_not():
    tables = Base.metadata.tables
    assert set(RLS_TABLES) | set(RLS_CHILD_TABLES) | WITHOUT_POLICY == set(tables)
    assert all("tenant_id" in tables[name].c for name in RLS_TABLES)
    for name, (column, parent) in RLS_CHILD_TABLES.items():
        assert {key.column.table.name for key in tables[name].c[column].foreign_keys} == {parent}


class _Session:
    def __init__(self):
        self.info: dict = {}

    def in_transaction(self):
        return False

    async def commit(self): ...

    async def rollback(self): ...

    async def close(self): ...


async def _tenant_of_session(path, headers=()):
    session = _Session()
    container = SimpleNamespace(database=SimpleNamespace(session=lambda: session))
    request = Request({"type": "http", "method": "GET", "path": path, "headers": list(headers)})
    async with asynccontextmanager(get_scoped_container)(request, container):
        return session.info.get(_TENANT_KEY)


@pytest.mark.asyncio
async def test_a_request_is_tied_to_its_tenant_and_public_routes_are_not():
    tenant = str(uuid4())
    header = [(b"x-tenant-id", tenant.encode())]
    assert await _tenant_of_session("/api/v1/agents", header) == tenant
    assert await _tenant_of_session("/api/v1/webhooks/sources/x", header) is None
    assert await _tenant_of_session("/api/v1/widget/wgt_x/chat", header) is None


def test_every_transaction_of_a_scoped_session_names_the_tenant():
    engine = create_engine("sqlite://")
    named = []

    @event.listens_for(engine, "connect")
    def _functions(connection, _):
        connection.create_function("set_config", 3, lambda name, value, local: named.append((name, value, local)))

    with Session(engine) as session:
        session.execute(text("select 1"))
        session.commit()
        assert named == []
        session.info[_TENANT_KEY] = "t1"
        for _ in range(2):
            session.execute(text("select 1"))
            session.commit()
    assert named == [("app.tenant_id", "t1", 1)] * 2
