import { cookies } from "next/headers";
import { NextResponse } from "next/server";

import { setAuthCookies, setDisplayNameCookie } from "@/lib/auth/cookies";
import {
  decodeAccessToken,
  GatewayError,
  gatewayJson,
  sessionFromClaims,
  tokensFromData,
} from "@/lib/auth/gateway";
import { requestOrigin } from "@/lib/auth/origin";

const str = (value: unknown) => (typeof value === "string" ? value.trim() : "");

export async function POST(request: Request) {
  const body = await request.json().catch(() => null);

  const email = str(body?.email);
  const password = typeof body?.password === "string" ? body.password : "";
  const firstName = str(body?.firstName);
  const lastName = str(body?.lastName);
  const inviteToken = str(body?.inviteToken);

  if (!email || !password) {
    return NextResponse.json({ error: "Email and password are required." }, { status: 400 });
  }

  try {
    const data = await gatewayJson<Record<string, unknown>>(
      "/api/auth/register",
      {
        method: "POST",
        body: {
          email,
          password,
          ...(firstName && { firstName }),
          ...(lastName && { lastName }),
          // IAM ignores a token that doesn't match the registering email
          // rather than failing the signup (see register() in auth.service),
          // so passing it through is always safe.
          ...(inviteToken && { inviteToken }),
        },
      },
      requestOrigin(request),
    );

    // Depending on tenant settings IAM either signs the new user straight in
    // or requires email verification first — handle both honestly instead of
    // assuming one.
    const tokens = tokensFromData(data);
    if (tokens) {
      const cookieStore = await cookies();
      setAuthCookies(cookieStore, tokens);

      const session = sessionFromClaims(decodeAccessToken(tokens.accessToken));
      // Already have it from the form itself — no need to round-trip to GET /auth/me for data
      // the registering user just typed in.
      const displayName = [firstName, lastName].filter(Boolean).join(" ");
      if (displayName) {
        session.displayName = displayName;
        setDisplayNameCookie(cookieStore, displayName, tokens.accessExpiresIn ?? 15 * 60);
      }

      return NextResponse.json({
        authenticated: true,
        user: session,
      });
    }

    return NextResponse.json({
      authenticated: false,
      message:
        typeof data?.message === "string"
          ? data.message
          : "Account created. Check your email to verify your address, then sign in.",
    });
  } catch (error) {
    const status = error instanceof GatewayError ? error.status : 502;
    const message = error instanceof GatewayError ? error.message : "Registration failed.";
    return NextResponse.json({ error: message }, { status });
  }
}
