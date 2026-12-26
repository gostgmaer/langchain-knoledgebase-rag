# Middleware authentication
from __future__ import annotations

import httpx
from dependency_injector.wiring import Provide, inject
from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, Response

from packages.auth.service import AuthService, NoTenantError
from packages.config.loader import settings
from packages.infrastructure.container import ApplicationContainer
from packages.shared.access import set_can_read_restricted, set_user


class AuthenticationMiddleware(BaseHTTPMiddleware):
    """
    Resolves the current user from an `Authorization: Bearer <token>`
    header via the IAM service.

    Fails open: if the header is absent, or IAM rejects the token or
    is unreachable, `request.state.current_user` stays None and
    TenantMiddleware's existing header-or-default fallback (which runs
    before this, see packages/api/middleware/__init__.py's registration
    order) is left untouched. Only a genuinely verified user overrides
    the tenant/user IDs already on request.state — real permission
    enforcement (packages/api/dependencies.py's require_permission)
    only activates once that happens.
    """

    AUTH_HEADER = "Authorization"
    AUTH_SCHEME = "Bearer "

    # Reachable without a token even when AUTH_REQUIRED is on. /api/v1/widget/ is the public
    # embeddable chat widget (docs/BUGS.md item 37) — its own origin allowlist and rate limit are
    # the real gate, not a token; see packages/api/routers/widget.py's module docstring.
    PUBLIC_PREFIXES = ("/api/v1/health", "/api/v1/auth/refresh", "/api/v1/webhooks/", "/api/v1/widget/")
    PUBLIC_PATHS = ("/docs", "/redoc", "/openapi.json")

    @classmethod
    def _is_public(cls, request: Request) -> bool:
        path = request.url.path
        return (
            request.method == "OPTIONS"
            or path in cls.PUBLIC_PATHS
            or path.startswith(cls.PUBLIC_PREFIXES)
        )

    @staticmethod
    def _deny(status_code: int, detail: str) -> Response:
        headers = {"WWW-Authenticate": "Bearer"} if status_code == 401 else None
        return JSONResponse({"detail": detail}, status_code=status_code, headers=headers)

    @inject
    async def dispatch(
        self,
        request: Request,
        call_next,
        auth_service: AuthService = Provide[ApplicationContainer.iam.auth_service],
    ) -> Response:

        request.state.current_user = None

        header = request.headers.get(self.AUTH_HEADER)

        access_token = None
        if header and header.startswith(self.AUTH_SCHEME):
            access_token = header[len(self.AUTH_SCHEME):]

        required = settings.api.auth_required

        if required and not access_token and not self._is_public(request):
            return self._deny(401, "Authentication required.")

        try:
            current_user = await auth_service.resolve(access_token, fail_open=not required)
        except httpx.HTTPError:
            if not self._is_public(request):
                return self._deny(503, "Could not reach the IAM service.")
            current_user = None
        except NoTenantError:
            if self._is_public(request):
                return await call_next(request)
            return self._deny(
                403,
                "Your account is not a member of any workspace yet. "
                "Ask a workspace admin to invite you, then sign in again.",
            )

        if required and access_token and current_user is None and not self._is_public(request):
            return self._deny(401, "Invalid or expired access token.")

        if (
            current_user is not None
            and settings.api.require_verified_email
            and current_user.is_email_verified is False
            and not self._is_public(request)
        ):
            return self._deny(
                403,
                "Verify your email address to continue. Check your inbox for the verification link.",
            )

        if current_user is not None:
            request.state.current_user = current_user
            request.state.tenant_id = str(current_user.tenant_id)
            request.state.user_id = str(current_user.id)

        # Restricted documents are readable by administrators only. Anonymous development mode
        # (AUTH_REQUIRED off) keeps its legacy everything-open behaviour.
        if current_user is not None:
            clearance = bool(set(current_user.roles) & set(settings.api.admin_roles))
        else:
            clearance = not required
        set_can_read_restricted(clearance)
        set_user(str(current_user.id) if current_user is not None else None, current_user.roles if current_user is not None else ())

        return await call_next(request)
