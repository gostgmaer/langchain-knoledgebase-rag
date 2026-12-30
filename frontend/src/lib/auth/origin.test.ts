import { afterEach, describe, expect, it, vi } from "vitest";

import { requestOrigin } from "./origin";

// What a route handler receives in the production image, which listens on 0.0.0.0.
const request = (headers: Record<string, string>) =>
  ({ url: "http://0.0.0.0:3000/api/auth/login", headers: new Headers(headers) }) as Request;

describe("requestOrigin", () => {
  afterEach(() => vi.unstubAllEnvs());

  it("uses the host the browser asked for, not the interface the server listens on", () => {
    expect(requestOrigin(request({ host: "app.example.test" }))).toBe("http://app.example.test");
  });

  it("uses the scheme the browser used when TLS ends at a proxy", () => {
    expect(requestOrigin(request({ host: "app.example.test", "x-forwarded-proto": "https,http" }))).toBe(
      "https://app.example.test",
    );
  });

  it("prefers APP_URL", () => {
    vi.stubEnv("APP_URL", "https://public.example.test/");
    expect(requestOrigin(request({ host: "internal:3000" }))).toBe("https://public.example.test");
  });
});
