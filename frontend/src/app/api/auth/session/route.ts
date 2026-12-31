import { cookies } from "next/headers";
import { NextResponse } from "next/server";

import { validAccessToken } from "@/lib/auth/access-token";
import { DISPLAY_NAME_COOKIE, setDisplayNameCookie } from "@/lib/auth/cookies";
import { decodeAccessToken, fetchDisplayName, sessionFromClaims } from "@/lib/auth/gateway";

export async function GET(request: Request) {
  const cookieStore = await cookies();

  let accessToken: string | null;
  try {
    accessToken = await validAccessToken(request, cookieStore);
  } catch {
    // Not `user: null`: the visitor may well be signed in, we just can't tell right now.
    return NextResponse.json({ error: "Could not reach the sign-in service." }, { status: 503 });
  }
  if (!accessToken) return NextResponse.json({ user: null });

  const claims = decodeAccessToken(accessToken);
  const session = sessionFromClaims(claims);

  // Normally cached at login; only asks the RAG API when that cookie has expired.
  const displayName = cookieStore.get(DISPLAY_NAME_COOKIE)?.value ?? (await fetchDisplayName(accessToken));
  if (displayName) {
    session.displayName = displayName;
    if (!cookieStore.has(DISPLAY_NAME_COOKIE)) {
      setDisplayNameCookie(cookieStore, displayName, Math.max(1, Math.floor(claims.exp - Date.now() / 1000)));
    }
  }

  return NextResponse.json({ user: session });
}
