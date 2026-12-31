import { cookies } from "next/headers";
import { NextResponse } from "next/server";

import { validAccessToken } from "@/lib/auth/access-token";
import { GatewayError, gatewayJson } from "@/lib/auth/gateway";
import { requestOrigin } from "@/lib/auth/origin";

/**
 * Narrow, cookie-authenticated passthrough to the IAM gateway for the team /
 * invitation screens. The browser can't call the gateway directly (the access
 * token lives in an httpOnly cookie), so this attaches it server-side.
 *
 * Deliberately an explicit allowlist of method + path shape — not a generic
 * proxy — so this app can never be used to reach an IAM route it doesn't have
 * a screen for. IAM itself still enforces permissions on every call (invite
 * needs tenant:user:add and a verified email; accept only works for the
 * invite's own email), this just limits what's reachable at all.
 */
const ID = "[A-Za-z0-9_-]+";
const ROUTES: { method: string; pattern: RegExp }[] = [
  { method: "GET", pattern: /^rbac\/roles$/ },
  { method: "POST", pattern: new RegExp(`^tenants/${ID}/invite$`) },
  { method: "GET", pattern: new RegExp(`^tenants/${ID}/invitations$`) },
  { method: "DELETE", pattern: new RegExp(`^tenants/${ID}/invitations/${ID}$`) },
  { method: "POST", pattern: /^tenants\/invitations\/accept$/ },
  // The caller's own workspaces (workspace switcher).
  { method: "GET", pattern: /^tenants\/mine$/ },
  // Connected sign-in providers (Settings screen), limited to the three the
  // login page offers.
  { method: "GET", pattern: /^auth\/social\/accounts$/ },
  { method: "DELETE", pattern: /^auth\/social\/unlink\/(google|microsoft|facebook)$/ },
  // Platform-wide tenant directory (Tenants screen) — IAM itself enforces
  // tenant:read_all (super_admin only today), this just makes the route
  // reachable at all; a caller without it gets IAM's own 403, not a silent
  // empty list.
  { method: "GET", pattern: /^tenants$/ },
  // The caller's own profile (Settings screen).
  { method: "GET", pattern: /^profile$/ },
  { method: "PATCH", pattern: /^profile$/ },
  { method: "POST", pattern: /^auth\/password\/change$/ },
];

async function handle(request: Request, { params }: { params: Promise<{ path: string[] }> }) {
  const { path } = await params;
  const joined = path.join("/");

  if (!ROUTES.some((r) => r.method === request.method && r.pattern.test(joined))) {
    return NextResponse.json({ error: "Not found." }, { status: 404 });
  }

  let accessToken: string | null;
  try {
    accessToken = await validAccessToken(request, await cookies());
  } catch {
    return NextResponse.json({ error: "Could not reach the sign-in service. Please try again." }, { status: 503 });
  }
  if (!accessToken) {
    return NextResponse.json({ error: "Not signed in." }, { status: 401 });
  }

  const url = new URL(request.url);
  const body = request.method === "GET" || request.method === "DELETE" ? undefined : await request.json().catch(() => ({}));

  try {
    const data = await gatewayJson(
      `/api/${joined}${url.search}`,
      { method: request.method, body, accessToken },
      requestOrigin(request),
    );
    return NextResponse.json({ data });
  } catch (error) {
    const status = error instanceof GatewayError ? error.status : 502;
    const message = error instanceof GatewayError ? error.message : "Request failed.";
    return NextResponse.json({ error: message }, { status });
  }
}

export { handle as GET, handle as POST, handle as PATCH, handle as DELETE };
