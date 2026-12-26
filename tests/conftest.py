from __future__ import annotations

import os
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import uuid4

# Must run before any packages.* import: pydantic-settings lets real environment
# variables win over .env.
#
# 1. API tests exercise routes anonymously; a developer's .env with
#    AUTH_REQUIRED=true must not turn them all into 401s.
os.environ["AUTH_REQUIRED"] = "false"

# 2. .env points at the compose service names (postgres / redis), which only
#    resolve inside the compose network. When the suite runs on the host,
#    use the ports docker-compose.yml publishes instead.
if not Path("/.dockerenv").exists():
    for _var, _host, _published in (
        ("DATABASE_URL", "@postgres:5432", "@127.0.0.1:5442"),
        ("REDIS_URL", "//redis:6379", "//127.0.0.1:6389"),
    ):
        _value = os.environ.get(_var)
        if _value is None:
            for _line in Path(".env").read_text().splitlines() if Path(".env").exists() else []:
                if _line.startswith(f"{_var}="):
                    _value = _line.split("=", 1)[1].split("#", 1)[0].strip()
        if _value and _host in _value:
            os.environ[_var] = _value.replace(_host, _published)

import pytest_asyncio
from dependency_injector import providers
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from packages.infrastructure.container import ApplicationContainer
from packages.infrastructure.database.session import current_session
from packages.shared.logging import configure_logger

# As the app does at startup. structlog's unconfigured renderer prints all local variables with every
# logged exception, which takes over a minute when a container or app is among them.
configure_logger()


class _RBACDisabledFeatureFlagService:
    """
    Deterministic stand-in for FeatureFlagService in API tests.

    The real service (packages/infrastructure/container/feature_flags.py)
    is wired directly onto `database.session_factory` — a raw, un-
    overridden `async_sessionmaker` — not `database.session`, so it always
    talks to the real, live dev database and is unaffected by the
    `client` fixture's transaction-rollback override. That means any
    route gated by `require_role`/`require_permission` would depend on
    whatever `enable_rbac`'s real, currently-committed value happens to
    be (confirmed live: it's `False` right now, but this session's own
    manual verification work flipped it `True` earlier — genuinely
    mutable external state a test suite shouldn't depend on). This fake
    keeps RBAC deterministically off for every API test, matching the
    documented default.
    """

    async def get_effective(self, key: str, tenant_id) -> bool:
        return False

    def invalidate(self, key: str, tenant_id=None) -> None:
        pass


class _InMemoryPlatformSettingsService:
    """
    Deterministic stand-in for PlatformSettingsService in API tests — same reasoning as
    `_RBACDisabledFeatureFlagService` above: the real service (packages/infrastructure/container/
    platform_settings.py) is wired onto `database.session_factory`, unaffected by this fixture's
    `database.session` rollback override, so without this fake, every `PATCH /platform-settings`
    an API test makes would write a real, permanent override row into the live dev database (and
    `DynamicCORSMiddleware`/`RateLimitMiddleware`, which read through this same service on every
    request, would start enforcing whatever a previous test run left behind). An in-memory dict
    keeps every test isolated and starting from "nothing overridden," while still exercising the
    real router's own validation logic (packages/api/routers/platform_settings.py runs that
    before ever calling this fake's `.set()`).
    """

    def __init__(self) -> None:
        from packages.application.services.platform_settings_service import SETTINGS

        self._specs = {spec.key: spec for spec in SETTINGS}
        self._overrides: dict[str, object] = {}

    async def get(self, key: str):
        if key in self._overrides:
            return self._overrides[key]
        return self._specs[key].default

    async def set(self, key: str, value, *, updated_by=None) -> None:
        if value is None:
            self._overrides.pop(key, None)
        else:
            self._overrides[key] = value

    def invalidate(self, key: str) -> None:
        pass

    async def effective_values(self) -> dict:
        return {key: await self.get(key) for key in self._specs}


@pytest_asyncio.fixture
async def container() -> AsyncIterator[ApplicationContainer]:
    """
    One real ApplicationContainer per test, wired against this dev
    environment's actual .env (the same Postgres/Redis this session has
    been manually verifying against all day) — not a mock, matching
    every other verification done this session. Constructing it wires
    `packages.api` (see packages/api/lifespan.py's own comment on this),
    which is enough for `Depends(Provide[...])`-style injection to work
    in route handlers without running the full app lifespan (checkpointer/
    OTel/job-queue startup) that individual tests don't need.

    Function-scoped, not session-scoped, on purpose: pytest-asyncio
    hands each test function its own event loop by default, and a
    SQLAlchemy async engine's connection pool is bound to whichever
    loop was running when it was first resolved — sharing one engine
    (and its asyncpg connections) across tests running on different
    event loops raises `RuntimeError: Event loop is closed` at
    teardown, confirmed live while building this fixture. A fresh
    container (and therefore a fresh, correctly-loop-bound engine) per
    test avoids that entirely, at the cost of a new connection pool
    per test — fine at this suite's size.
    """
    app_container = ApplicationContainer()
    try:
        yield app_container
    finally:
        engine = app_container.database.engine()
        await engine.dispose()
        app_container.unwire()


@pytest_asyncio.fixture
async def db_session(container: ApplicationContainer) -> AsyncIterator[AsyncSession]:
    """
    One real transaction against the live dev Postgres per test, rolled
    back unconditionally at teardown — including anything the code under
    test itself commits. `join_transaction_mode="create_savepoint"` makes
    an inner `session.commit()` (e.g. packages/api/dependencies.py's
    request_scoped_session, which every repository call goes through)
    release a SAVEPOINT instead of a real COMMIT, so the rollback below
    still discards everything.

    Bound onto the same `current_session` ContextVar the app itself reads
    (packages/infrastructure/database/session.py's `resolve_session`), so
    any repository/service resolved through `container` during the test
    transparently shares this one session instead of opening its own.

    `expire_on_commit=False`, matching `create_session_factory`'s real
    production session exactly (docs/BUGS.md F3) — without it, this
    fixture's session behaves differently from every real request's:
    any service that commits and then immediately reads an attribute off
    the object it just committed (e.g. ConversationService.create()
    building its Pydantic response right after `await self._uow.commit()`)
    hits a `MissingGreenlet` error here that can never happen against the
    real session, since SQLAlchemy would otherwise expire and try to
    lazily reload that attribute outside of an active greenlet context.
    """
    engine = container.database.engine()
    connection = await engine.connect()
    trans = await connection.begin()
    session = AsyncSession(bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False)

    token = current_session.set(session)
    try:
        yield session
    finally:
        current_session.reset(token)
        await session.close()
        await trans.rollback()
        await connection.close()


class _SameSessionFactory:
    """
    Adapts a single already-open `db_session` into the `session_factory` callable shape
    (`Callable[[], AsyncSession] | async_sessionmaker`) that services like AuditService,
    PlatformSettingsService and retention_service.purge_expired take — calling it returns an
    async context manager yielding the *same* session every time, so a service's own internal
    `async with self._session_factory() as session: ... await session.commit()` still lands on
    the one connection the `db_session` fixture is wrapping in a rolled-back outer transaction,
    instead of opening a second, unrelated connection that would see none of the test's setup
    and whose own commit would need its own rollback.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def __call__(self) -> _SameSessionFactory:
        return self

    async def __aenter__(self) -> AsyncSession:
        return self._session

    async def __aexit__(self, *exc: object) -> bool:
        return False


@pytest_asyncio.fixture
def session_factory(db_session: AsyncSession) -> _SameSessionFactory:
    """A `session_factory` for services that take one, bound to the test's real `db_session`."""
    return _SameSessionFactory(db_session)


@pytest_asyncio.fixture
async def client(container: ApplicationContainer) -> AsyncIterator[AsyncClient]:
    """
    An async HTTP client driving the real FastAPI app in-process via
    `ASGITransport` — deliberately not Starlette's synchronous
    `TestClient`, which runs the ASGI app in a separate thread/event
    loop via its own portal. That would hand the raw asyncpg connection
    opened below to a *different* event loop than the one that created
    it, which asyncpg/SQLAlchemy don't support. `ASGITransport` runs the
    whole request on this same test's event loop instead.

    Every request through this client shares one rolled-back transaction
    (same savepoint technique as `db_session` above), via a Factory
    override on `container.database.session` bound to one held-open
    connection — a Factory rather than a fixed session object because
    `request_scoped_session` closes the session it resolves at the end
    of every request, so a single fixed session object wouldn't survive
    a test that makes more than one request.

    Does not run the app's real `lifespan()` — that also stands up the
    Postgres checkpointer, OpenTelemetry, and the arq job queue, none of
    which the route tests below exercise, and `lifespan()` is already
    covered by every live manual/uvicorn run done this session.
    """
    from packages.api.app import app

    engine = container.database.engine()
    connection = await engine.connect()
    trans = await connection.begin()

    def _make_session() -> AsyncSession:
        # Like production's resolve_session(): everything inside one request shares its session.
        bound = current_session.get()
        if bound is not None:
            return bound
        # expire_on_commit=False like production's session factory, see db_session above.
        return AsyncSession(bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False)

    container.database.session.override(providers.Factory(_make_session))
    container.feature_flags.service.override(providers.Object(_RBACDisabledFeatureFlagService()))
    container.platform_settings.service.override(providers.Object(_InMemoryPlatformSettingsService()))
    app.state.container = container

    try:
        # Its own address per test: anonymous requests are rate limited by address, so the whole suite
        # would otherwise share one minute's allowance.
        transport = ASGITransport(app=app, client=(f"test-{uuid4()}", 123))
        async with AsyncClient(transport=transport, base_url="http://testserver") as http_client:
            yield http_client
    finally:
        container.database.session.reset_override()
        container.feature_flags.service.reset_override()
        container.platform_settings.service.reset_override()
        await trans.rollback()
        await connection.close()
