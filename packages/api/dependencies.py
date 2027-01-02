# API dependencies
from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

from dependency_injector.wiring import Provide, inject
from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from packages.api.middleware.authentication import AuthenticationMiddleware
from packages.config.loader import settings
from packages.graph.manager import GraphManager
from packages.infrastructure.ai.manager import LLMManager
from packages.infrastructure.container import ApplicationContainer
from packages.infrastructure.database.session import current_session, scope_to_tenant
from packages.memory.manager import MemoryManager
from packages.sdk.iam.models import CurrentUser
from packages.tools.manager import ToolManager

# NOTE: dependency-injector's wiring does not see markers inside
# Annotated[...] metadata — keep Depends(Provide[...]) as a default value.
#
# NOTE: never put @inject on a dependency that yields. Its wrapper does not pass an exception raised
# by the route into the generator, so the cleanup (rollback, closing the session) only ran whenever
# the garbage collector got to it, holding a pooled connection for every 4xx/5xx until then. Take the
# container from get_container instead.


#
# Root Container
#


@inject
async def get_container(
    container: ApplicationContainer = Depends(Provide[ApplicationContainer]),
) -> ApplicationContainer:
    return container


async def get_db_session(
    container: ApplicationContainer = Depends(get_container),
):
    session = container.database.session()
    try:
        yield session
    finally:
        await session.close()


@asynccontextmanager
async def request_scoped_session(
    container: ApplicationContainer,
    tenant_id: UUID | None = None,
) -> AsyncIterator[AsyncSession]:
    """
    Opens one session for the lifetime of a single request and binds it
    onto `current_session` (packages/infrastructure/database/session.py),
    so every repository/memory-store construction reached from this
    request shares one session instead of each opening its own (which
    either leaks a connection or breaks shared-transaction consistency
    across repos touched in the same request).

    Bound via a ContextVar rather than a container-level provider
    override: the container is one shared, process-wide instance, and
    two requests (or worker jobs — this is also used by
    packages/worker/jobs.py) running concurrently in the same event
    loop would otherwise stomp on each other's override, closing a
    session another task's already-resolved repositories are still
    using mid-flight. A ContextVar is isolated per-asyncio-Task, which
    is what actually makes concurrent use of the same container safe.

    Commits once at the end of a successful request, rolls back on
    exception. Repositories (packages/infrastructure/repositories/base.py)
    only flush(), never commit() — that's correct for them, since several
    repository calls in one request should share one transaction; this is
    the actual transaction boundary.

    With `tenant_id`, the database hides every other tenant's rows from the session.
    """
    session = container.database.session()
    token = current_session.set(session)
    try:
        if tenant_id is not None:
            await scope_to_tenant(session, tenant_id)
        yield session
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    finally:
        try:
            current_session.reset(token)
        except ValueError:
            # A cancelled/superseded request (e.g. a client aborting a
            # fetch) can have this cleanup run via a task/Context other
            # than the one `.set()` was called from, which makes
            # `.reset()` raise rather than actually resetting anything.
            # Harmless to skip — the closing below is what actually
            # matters, and skipping it (the original bug here) is what
            # was leaking a connection out of the pool on every one of
            # these instead.
            pass
        await session.close()


async def get_scoped_container(
    request: Request,
    container: ApplicationContainer = Depends(get_container),
) -> AsyncIterator[ApplicationContainer]:
    """
    Use as `Depends(get_scoped_container, scope="function")`. FastAPI's default scope runs the code
    after `yield` (the commit) once the response has been sent: the client could be told a change
    succeeded before it was saved, or although saving it then failed.

    The session is tied to the caller's tenant, except on routes open without a token (website chat,
    webhooks): those find out which tenant they serve from the row they look up.
    """
    tenant_id = None
    if not AuthenticationMiddleware.is_public(request):
        tenant_id = require_uuid_header(request, "X-Tenant-ID", default=DEFAULT_TENANT_ID)
    async with request_scoped_session(container, tenant_id):
        yield container


#
# Well-known, fixed IDs used only as a fallback when a caller doesn't
# send X-Tenant-ID/X-User-ID, so the API is testable (curl, cli.py, the
# API docs "Try it out" button) without hand-generating UUIDs first.
# Real callers should still send their own — these are never invented
# silently for a header that's present but malformed.
#
DEFAULT_TENANT_ID = UUID("00000000-0000-0000-0000-000000000001")
DEFAULT_USER_ID = UUID("00000000-0000-0000-0000-000000000002")


def can_override_tenant(user: CurrentUser) -> bool:
    """True for platform operators (TENANT_OVERRIDE_ROLES, default super_admin)."""
    return bool(set(user.roles) & set(settings.api.tenant_override_roles))


def require_uuid_header(
    request: Request,
    header: str,
    default: UUID | None = None,
) -> UUID:
    # A verified IAM identity is authoritative: the client-supplied
    # tenant/user headers must never be able to override it (spoofing).
    verified = getattr(request.state, "current_user", None)
    if verified is not None:
        if header.lower() == "x-tenant-id":
            # Platform operators may act on behalf of another tenant.
            override = request.headers.get(header)
            if override and can_override_tenant(verified):
                try:
                    return UUID(override)
                except ValueError as exc:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"{header} must be a valid UUID.",
                    ) from exc
            return verified.tenant_id
        if header.lower() == "x-user-id":
            return verified.id

    raw = request.headers.get(header)
    if not raw:
        if default is not None:
            return default
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{header} header is required.",
        )
    try:
        return UUID(raw)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{header} must be a valid UUID.",
        ) from exc


#
# IAM
#
# The current user is resolved by AuthenticationMiddleware (see
# packages/api/middleware/authentication.py) and stashed on
# request.state — it fails open, so current_user is None whenever no
# token was presented or IAM rejected/couldn't be reached. Permission
# checks below mirror that: they only enforce once a real, verified
# user is present.
#


async def get_current_user(
    request: Request,
) -> CurrentUser | None:
    return getattr(request.state, "current_user", None)


async def _rbac_enabled(request: Request) -> bool:
    """
    Reads the dynamic `enable_rbac` feature flag (Feature Flags,
    docs/mvpRAG.md v1.1) instead of the static
    `settings.features.enable_rbac` directly — this is what gives the
    new Feature Flags system one real, observable live effect: toggle
    it via `PATCH /feature-flags/{id}/toggle` and RBAC enforcement
    turns on/off within the cache's 30s TTL, no redeploy. Falls back
    to the static settings value as the seed default when no DB row
    exists yet (FeatureFlagService.get_effective's own fallback).
    """

    container: ApplicationContainer = request.app.state.container
    tenant_id = getattr(request.state, "tenant_id", None)
    service = container.feature_flags.service()
    return await service.get_effective("enable_rbac", tenant_id)


def conversation_visible_to(
    conversation,
    tenant_id: UUID,
    current_user: CurrentUser | None,
) -> bool:
    """
    A conversation is visible only inside its own tenant, and within it only to its owner or an
    administrator. Anonymous development mode (AUTH_REQUIRED off, no verified user) keeps the
    legacy tenant-only check. Callers answer "not visible" with 404, never 403, so the existence
    of someone else's conversation id is not revealed.
    """
    if conversation.tenant_id != tenant_id:
        return False
    if current_user is None:
        return True
    if set(current_user.roles) & set(settings.api.admin_roles):
        return True
    return conversation.user_id == current_user.id


def require_permission(code: str):
    """
    FastAPI dependency factory: raises 401 if no verified user is
    present, 403 if they lack the given permission code. `roles`/
    `permissions` on `CurrentUser` are plain string codes (e.g.
    `"user:read"`), matching the real IAM service's JWT claim shape
    (`packages/sdk/iam/models.py`), not `{id, name, code}` objects.

    Gated behind the dynamic `enable_rbac` feature flag (see
    `_rbac_enabled` above) — a master kill-switch, default off. While
    off, this no-ops entirely regardless of whether a route uses it,
    so attaching `Depends(require_permission(...))` to a route today
    is inert until the flag flips on — deliberately, since the real
    IAM integration (`packages/sdk/iam/`) was only just corrected
    against the live service and hasn't been verified end-to-end with
    real credentials yet (see `docs/CHANGELOG.md`).
    """

    async def _check(
        request: Request,
        current_user: CurrentUser | None = Depends(get_current_user),
    ) -> None:
        if not await _rbac_enabled(request):
            return

        if current_user is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required.",
            )

        if code not in current_user.permissions:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Missing required permission: {code}",
            )

    return _check


def require_admin():
    """
    Admin-only guard for mutating configuration routes. Active whenever
    AUTH_REQUIRED is on (independent of the enable_rbac flag); a no-op
    otherwise so the legacy anonymous dev flow keeps working. Any role in
    ADMIN_ROLES qualifies.
    """

    async def _check(
        current_user: CurrentUser | None = Depends(get_current_user),
    ) -> None:
        if not settings.api.auth_required:
            return

        if current_user is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required.",
            )

        if not set(current_user.roles) & set(settings.api.admin_roles):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Administrator role required.",
            )

    return _check


def require_super_admin():
    """Platform-operator-only guard (TENANT_OVERRIDE_ROLES). Active with AUTH_REQUIRED."""

    async def _check(
        current_user: CurrentUser | None = Depends(get_current_user),
    ) -> None:
        if not settings.api.auth_required:
            return

        if current_user is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required.",
            )

        if not can_override_tenant(current_user):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Platform administrator role required.",
            )

    return _check


def require_role(code: str):
    """Same as require_permission, checked against roles instead."""

    async def _check(
        request: Request,
        current_user: CurrentUser | None = Depends(get_current_user),
    ) -> None:
        if not await _rbac_enabled(request):
            return

        if current_user is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required.",
            )

        if code not in current_user.roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Missing required role: {code}",
            )

    return _check


#
# AI
#


@inject
async def get_ai_manager(
    manager: LLMManager = Depends(Provide[ApplicationContainer.ai.manager]),
) -> LLMManager:
    return manager


#
# Graph
#


@inject
async def get_graph_manager(
    manager: GraphManager = Depends(Provide[ApplicationContainer.graph.manager]),
) -> GraphManager:
    return manager


#
# Memory
#


@inject
async def get_memory_manager(
    manager: MemoryManager = Depends(Provide[ApplicationContainer.memory.manager]),
) -> MemoryManager:
    return manager


#
# Tools
#


@inject
async def get_tool_manager(
    manager: ToolManager = Depends(Provide[ApplicationContainer.tools.manager]),
) -> ToolManager:
    return manager
