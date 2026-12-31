import "server-only";

import { decodeJwt } from "jose";
import { headers } from "next/headers";

import { trustedProxyCount, visitorIp } from "@/lib/auth/visitor-ip";
import type { Role, Session } from "@/lib/session";

// Server-only client for the auth gateway at
// c:\Users\kisho\WorkSpace\Backend\web-agency-backend-api — never called
// from the browser. This app's Next.js route handlers
// (app/api/auth/*/route.ts) are the only callers, which is what makes the
// gateway's SameSite=Strict cookies a non-issue: they're set on server-to-
// server responses this app never forwards, and we mint our own
// same-origin cookies instead (see lib/auth/cookies.ts).
const GATEWAY_URL = process.env.AUTH_GATEWAY_URL ?? "http://localhost:3301";

export class GatewayError extends Error {
  status: number;

  constructor(message: string, status: number) {
    super(message);
    this.name = "GatewayError";
    this.status = status;
  }
}

export interface GatewayTokens {
  accessToken: string;
  refreshToken: string;
  accessExpiresIn?: number;
  refreshExpiresIn?: number;
}

// IAM limits sign-ins per address. Every call here comes from this server, so without the visitor's
// own address all users share one allowance (5 sign-ins a minute for everybody together).
async function visitorHeaders(): Promise<Record<string, string>> {
  const ip = visitorIp((await headers()).get("x-forwarded-for"));
  return ip ? { "X-Forwarded-For": ip } : {};
}

// The gateway's CSRF-origin guard (web-agency-backend-api/app.js) rejects
// any state-changing request with neither an Origin nor a Referer header.
// Node's server-side fetch sends neither by default (only browsers do),
// so every call here must pass this app's own origin explicitly — it's
// the honest value anyway, since we're a trusted BFF acting on behalf of
// whichever origin the browser actually loaded this app from.
async function gatewayFetch(path: string, init: RequestInit, origin: string): Promise<GatewayTokens> {
  const visitor = trustedProxyCount() > 0 ? await visitorHeaders() : {};
  let response: Response;
  try {
    response = await fetch(`${GATEWAY_URL}${path}`, {
      ...init,
      headers: { "Content-Type": "application/json", Origin: origin, ...visitor, ...init.headers },
    });
  } catch {
    throw new GatewayError(
      "Could not reach the auth gateway — check AUTH_GATEWAY_URL is pointed at a running instance.",
      502,
    );
  }

  const json = await response.json().catch(() => null);

  if (!response.ok) {
    throw new GatewayError(json?.message ?? "Authentication failed.", response.status);
  }

  // IAM wraps every response in an envelope: {success, data: {accessToken,
  // refreshToken, ...}, message, ...} — confirmed against a real login
  // response, not just the gateway's own source (which reads through the
  // same envelope before re-serving it here unchanged).
  const data = json?.data;

  if (!data?.accessToken || !data?.refreshToken) {
    throw new GatewayError("Gateway response did not include tokens.", 502);
  }

  return {
    accessToken: data.accessToken,
    refreshToken: data.refreshToken,
    accessExpiresIn: data.accessExpiresIn,
    refreshExpiresIn: data.refreshExpiresIn,
  };
}

// Where the *browser* is sent for OAuth redirects (social login start).
// Distinct from GATEWAY_URL because that one is server-to-server and may be
// an internal hostname the browser can't resolve; defaults to it for local dev.
export const GATEWAY_PUBLIC_URL = process.env.AUTH_GATEWAY_PUBLIC_URL ?? GATEWAY_URL;

function messageFrom(json: unknown, fallback: string): string {
  const message = (json as { message?: unknown } | null)?.message;
  // class-validator failures come back as string[] — join rather than
  // showing "[object Object]" or dropping all but the first problem.
  if (Array.isArray(message)) return message.join(" ");
  return typeof message === "string" && message ? message : fallback;
}

/**
 * Generic JSON call to the gateway, optionally authenticated with the
 * caller's own access token (forwarded from our httpOnly cookie — never
 * from client-supplied headers). Returns IAM's envelope `data` when present.
 */
export async function gatewayJson<T = unknown>(
  path: string,
  init: { method?: string; body?: unknown; accessToken?: string },
  origin: string,
): Promise<T> {
  const visitor = trustedProxyCount() > 0 ? await visitorHeaders() : {};
  let response: Response;
  try {
    response = await fetch(`${GATEWAY_URL}${path}`, {
      method: init.method ?? "GET",
      cache: "no-store",
      headers: {
        "Content-Type": "application/json",
        Origin: origin,
        ...visitor,
        ...(init.accessToken ? { Authorization: `Bearer ${init.accessToken}` } : {}),
      },
      body: init.body === undefined ? undefined : JSON.stringify(init.body),
    });
  } catch {
    throw new GatewayError(
      "Could not reach the auth gateway — check AUTH_GATEWAY_URL is pointed at a running instance.",
      502,
    );
  }

  const json = await response.json().catch(() => null);

  if (!response.ok) {
    throw new GatewayError(messageFrom(json, "Request failed."), response.status);
  }

  return ((json as { data?: T } | null)?.data ?? json) as T;
}

export function tokensFromData(data: unknown): GatewayTokens | null {
  const d = data as Partial<GatewayTokens> | null;
  if (!d?.accessToken || !d?.refreshToken) return null;
  return {
    accessToken: d.accessToken,
    refreshToken: d.refreshToken,
    accessExpiresIn: d.accessExpiresIn,
    refreshExpiresIn: d.refreshExpiresIn,
  };
}

export function gatewayLogin(email: string, password: string, origin: string): Promise<GatewayTokens> {
  return gatewayFetch(
    "/api/auth/login",
    { method: "POST", body: JSON.stringify({ email, password }) },
    origin,
  );
}

// The gateway reads the refresh token from its own cookie, which this server-to-server call has to
// supply itself; without it, refresh answers 401 and logout leaves the IAM session open. The body
// carries it too, for a gateway that passes these routes straight on to IAM.
const refreshCookie = (refreshToken: string) => ({ Cookie: `ea_refresh_token=${refreshToken}` });

// Keyed by the refresh token itself, so concurrent requests that read the same not-yet-rotated
// cookie (e.g. a page load's GET /api/auth/session racing several GET /api/rag/* calls right as
// the access token expires) share one in-flight gateway call instead of each firing their own.
// Without this, a gateway that rotates/invalidates a refresh token on use would let one of those
// concurrent refreshes succeed and the other(s) fail with a stale-token error, spuriously clearing
// a session that had just been refreshed correctly moments earlier by a sibling request.
//
// A successful result is kept for a short while after it arrives as well: a request that left the
// browser before the new cookies reached it still carries the old token, and IAM answers a reused
// refresh token by revoking the whole session.
const REUSE_WINDOW_MS = 60 * 1000;
const pendingRefreshes = new Map<string, Promise<GatewayTokens>>();

export function gatewayRefresh(refreshToken: string, origin: string): Promise<GatewayTokens> {
  const pending = pendingRefreshes.get(refreshToken);
  if (pending) return pending;

  const promise = gatewayFetch(
    "/api/auth/refresh",
    { method: "POST", body: JSON.stringify({ refreshToken }), headers: refreshCookie(refreshToken) },
    origin,
  );
  pendingRefreshes.set(refreshToken, promise);
  promise.then(
    () => setTimeout(() => pendingRefreshes.delete(refreshToken), REUSE_WINDOW_MS),
    () => pendingRefreshes.delete(refreshToken),
  );
  return promise;
}

export async function gatewayLogout(
  refreshToken: string | undefined,
  accessToken: string | undefined,
  origin: string,
): Promise<void> {
  try {
    await fetch(`${GATEWAY_URL}/api/auth/logout`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Origin: origin,
        ...(accessToken ? { Authorization: `Bearer ${accessToken}` } : {}),
        ...(refreshToken ? refreshCookie(refreshToken) : {}),
      },
      body: JSON.stringify({ refreshToken }),
    });
  } catch {
    // Best-effort — our own cookies are cleared by the caller regardless,
    // so a gateway/IAM outage shouldn't block the user from logging out.
  }
}

export interface AccessTokenClaims {
  userId: string;
  email: string;
  iamRole: string;
  roles: string[];
  tenantId: string;
  tenantSlug?: string;
  sessionId?: string;
  exp: number;
}

/**
 * Reads claims off the access token without verifying its signature. Safe
 * here specifically because this token only ever reaches our code two
 * ways: fresh from a direct HTTPS call to the gateway (trusted transport),
 * or out of our own httpOnly cookie (never readable/writable by browser
 * JS, so the trust boundary is "did our server set this cookie", not the
 * JWT signature). If this token is ever accepted from anywhere else —
 * a client-supplied header, for instance — it must be verified for real
 * against the gateway's JWKS first.
 */
export function decodeAccessToken(token: string): AccessTokenClaims {
  const claims = decodeJwt(token);
  const roles = (claims.roles as string[] | undefined) ?? [];
  const role = (claims.role as string | undefined) ?? roles[0] ?? "customer";

  return {
    userId: String(claims.sub),
    email: String(claims.email ?? ""),
    iamRole: role,
    roles,
    tenantId: String(claims.tenantId ?? ""),
    tenantSlug: claims.tenantSlug as string | undefined,
    sessionId: claims.sessionId as string | undefined,
    exp: claims.exp ?? 0,
  };
}

/**
 * IAM's role vocabulary (super_admin/tenant_admin/admin/...) doesn't line
 * up 1:1 with this app's three-tier nav model — collapse it explicitly
 * rather than assume a naming coincidence:
 *  - super_admin -> admin        (cross-tenant operator)
 *  - tenant_admin, admin -> tenant_admin  (elevated within one tenant)
 *  - anything else -> customer   (end user, chat-only)
 */
export function mapIamRoleToAppRole(iamRole: string): Role {
  if (iamRole === "super_admin") return "admin";
  if (iamRole === "tenant_admin" || iamRole === "admin") return "tenant_admin";
  return "customer";
}

export function sessionFromClaims(claims: AccessTokenClaims): Session {
  return {
    role: mapIamRoleToAppRole(claims.iamRole),
    userId: claims.userId,
    tenantId: claims.tenantId,
    displayName: claims.email,
  };
}

// The access token's own JWT claims don't carry first/last name (confirmed live: a decoded token
// has sub/email/tenantId/roles/etc, nothing else) — sessionFromClaims above falls back to the raw
// email for exactly that reason. This fetches the real thing from the RAG API's GET /auth/me
// (server-to-server, same as app/api/rag/[...path]/route.ts's own RAG_API_URL calls — never from
// the browser), meant to be called once at login/refresh and cached (see cookies.ts's
// DISPLAY_NAME_COOKIE), not on every session check. Fails soft: a real name is a nicety, not
// something worth ever blocking login or a page load over.
const RAG_API_URL = process.env.RAG_API_URL ?? "http://127.0.0.1:8088/api/v1";

export async function fetchDisplayName(accessToken: string): Promise<string | null> {
  try {
    const response = await fetch(`${RAG_API_URL}/auth/me`, {
      headers: { Authorization: `Bearer ${accessToken}` },
    });
    if (!response.ok) return null;

    const json = await response.json().catch(() => null);
    const firstName = typeof json?.data?.first_name === "string" ? json.data.first_name.trim() : "";
    const lastName = typeof json?.data?.last_name === "string" ? json.data.last_name.trim() : "";
    const fullName = [firstName, lastName].filter(Boolean).join(" ");

    return fullName || null;
  } catch {
    return null;
  }
}
