import { cookies } from "next/headers";
import { NextResponse } from "next/server";

import { validAccessToken } from "@/lib/auth/access-token";

/**
 * Same-origin proxy to the RAG API. The IAM access token lives in an httpOnly
 * cookie the browser can't read, so this attaches it as `Authorization:
 * Bearer` server-side. The RAG API (AUTH_REQUIRED=true) derives tenant and
 * user from that verified token - the X-Tenant-ID / X-User-ID headers the
 * client still sends are ignored there, so they can't be used to spoof.
 *
 * Bodies and responses are passed through untouched, so multipart uploads and
 * the SSE chat stream work as they do when calling the API directly.
 */
const RAG_API_URL = process.env.RAG_API_URL ?? "http://127.0.0.1:8088/api/v1";

// Hop-by-hop / recomputed headers that must not be copied across.
const SKIP_REQUEST_HEADERS = new Set(["host", "connection", "content-length", "cookie", "authorization"]);
const SKIP_RESPONSE_HEADERS = new Set(["content-encoding", "content-length", "transfer-encoding", "connection"]);

async function handle(request: Request, { params }: { params: Promise<{ path: string[] }> }) {
  const { path } = await params;

  let token: string | null;
  try {
    token = await validAccessToken(request, await cookies());
  } catch {
    return NextResponse.json({ message: "Could not reach the sign-in service. Please try again." }, { status: 503 });
  }
  if (!token) return NextResponse.json({ message: "Not signed in." }, { status: 401 });

  const incoming = new URL(request.url);
  const target = `${RAG_API_URL}/${path.map(encodeURIComponent).join("/")}${incoming.search}`;

  const headers = new Headers();
  request.headers.forEach((value, key) => {
    if (!SKIP_REQUEST_HEADERS.has(key.toLowerCase())) headers.set(key, value);
  });
  headers.set("Authorization", `Bearer ${token}`);

  const hasBody = request.method !== "GET" && request.method !== "HEAD";

  let upstream: Response;
  try {
    upstream = await fetch(target, {
      method: request.method,
      headers,
      body: hasBody ? await request.arrayBuffer() : undefined,
      redirect: "manual",
    });
  } catch {
    return NextResponse.json({ message: "Could not reach the RAG API." }, { status: 502 });
  }

  const responseHeaders = new Headers();
  upstream.headers.forEach((value, key) => {
    if (!SKIP_RESPONSE_HEADERS.has(key.toLowerCase())) responseHeaders.set(key, value);
  });

  return new Response(upstream.body, { status: upstream.status, headers: responseHeaders });
}

export { handle as GET, handle as POST, handle as PUT, handle as PATCH, handle as DELETE };
