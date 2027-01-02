from __future__ import annotations

import contextvars
from uuid import UUID

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
)
from sqlalchemy.orm import Session


def create_session_factory(
    engine: AsyncEngine,
) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        autoflush=False,
        expire_on_commit=False,
    )


_TENANT_KEY = "tenant_id"
_NAME_TENANT = text("SELECT set_config('app.tenant_id', :tenant, true)")


@event.listens_for(Session, "after_begin")
def _name_tenant(session, _transaction, connection) -> None:
    # The setting ends with its transaction, and one request may commit several times.
    if tenant := session.info.get(_TENANT_KEY):
        connection.execute(_NAME_TENANT, {"tenant": tenant})


async def scope_to_tenant(session: AsyncSession, tenant_id: UUID) -> None:
    """
    From here on the database itself hides other tenants' rows from this session (the policies in
    upgrades.py). Sessions that serve no single tenant (worker jobs, sign-in) are left unscoped.
    """
    session.info[_TENANT_KEY] = str(tenant_id)
    if session.in_transaction():
        await session.execute(_NAME_TENANT, {"tenant": str(tenant_id)})


# Holds the current request/job's session so every repository resolved
# during it shares one transaction. A ContextVar (rather than mutating
# a provider override on the shared, process-wide ApplicationContainer)
# is what makes this safe under concurrency: asyncio isolates a
# ContextVar's value per-Task, so two requests or worker jobs running
# concurrently in the same event loop each see only their own bound
# session, never each other's — a container-level `.override()` is
# mutable state shared by every task in the process and one task's
# override stomping another's is exactly what caused a real
# `IllegalStateChangeError` under concurrent load (a session getting
# close()'d by its own request while another task's repositories were
# still using it, having been resolved after that request clobbered
# the shared override).
current_session: contextvars.ContextVar[AsyncSession | None] = contextvars.ContextVar(
    "current_session", default=None
)


def resolve_session(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncSession:
    """
    Returns the session bound to the current task via `current_session`,
    if one is set, otherwise creates a fresh one. Caller is responsible
    for closing whichever it gets back.
    """
    bound = current_session.get()
    if bound is not None:
        return bound
    return session_factory()