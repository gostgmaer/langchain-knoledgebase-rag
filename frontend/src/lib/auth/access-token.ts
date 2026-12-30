import "server-only";

import type { cookies } from "next/headers";

import { ACCESS_COOKIE, clearAuthCookies, REFRESH_COOKIE, setAuthCookies } from "@/lib/auth/cookies";
import { decodeAccessToken, GatewayError, gatewayRefresh } from "@/lib/auth/gateway";
import { requestOrigin } from "@/lib/auth/origin";

// Refresh slightly early: a request landing right at expiry would otherwise race a clock
// difference between this server and the gateway/IAM.
const EXPIRY_SKEW_SECONDS = 30;

type CookieStore = Awaited<ReturnType<typeof cookies>>;

/**
 * The caller's access token, exchanged for a new one when it has expired and the refresh token is
 * still good. Every route that acts for the signed-in user goes through here, so whichever request
 * comes first after the access token's 15 minutes renews the session. Null means signed out.
 */
export async function validAccessToken(request: Request, cookieStore: CookieStore): Promise<string | null> {
  const accessToken = cookieStore.get(ACCESS_COOKIE)?.value;
  if (accessToken) {
    try {
      if (decodeAccessToken(accessToken).exp - EXPIRY_SKEW_SECONDS > Date.now() / 1000) return accessToken;
    } catch {
      /* unreadable: treat it as expired */
    }
  }

  const refreshToken = cookieStore.get(REFRESH_COOKIE)?.value;
  if (!refreshToken) {
    clearAuthCookies(cookieStore);
    return null;
  }

  try {
    const tokens = await gatewayRefresh(refreshToken, requestOrigin(request));
    setAuthCookies(cookieStore, tokens);
    return tokens.accessToken;
  } catch (error) {
    // Only a refusal ends the session. A gateway that is down or busy says nothing about the token.
    if (error instanceof GatewayError && (error.status === 401 || error.status === 403)) {
      clearAuthCookies(cookieStore);
      return null;
    }
    throw error;
  }
}
