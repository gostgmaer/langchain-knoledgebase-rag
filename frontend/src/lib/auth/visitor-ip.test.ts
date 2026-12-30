import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("server-only", () => ({}));
const incoming = vi.hoisted(() => ({ headers: new Headers() }));
vi.mock("next/headers", () => ({ headers: async () => incoming.headers }));

const { visitorIp } = await import("./visitor-ip");
const { gatewayLogin } = await import("./gateway");

describe("visitorIp", () => {
  it("trusts nothing when no proxy is configured", () => {
    expect(visitorIp("203.0.113.7", 0)).toBeNull();
  });

  it("uses the entry our proxy added, not the ones a visitor can make up", () => {
    expect(visitorIp("1.1.1.1, 203.0.113.7", 1)).toBe("203.0.113.7");
    expect(visitorIp("1.1.1.1, 203.0.113.7, 10.0.0.2", 2)).toBe("203.0.113.7");
    expect(visitorIp("2001:db8::1", 1)).toBe("2001:db8::1");
  });

  it("returns null for a missing, short or malformed list", () => {
    expect(visitorIp(null, 1)).toBeNull();
    expect(visitorIp("203.0.113.7", 2)).toBeNull();
    expect(visitorIp("not an address", 1)).toBeNull();
  });
});

describe("signing in", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
  });

  const sentAddress = async () => {
    const fetchMock = vi.fn<(url: string, init: RequestInit) => Promise<unknown>>(async () => ({
      ok: true,
      json: async () => ({ data: { accessToken: "a", refreshToken: "r" } }),
    }));
    vi.stubGlobal("fetch", fetchMock);
    incoming.headers = new Headers({ "x-forwarded-for": "1.1.1.1, 203.0.113.7" });
    await gatewayLogin("user@example.test", "pw", "https://app.example.test");
    return new Headers(fetchMock.mock.calls[0][1].headers).get("x-forwarded-for");
  };

  it("passes the visitor's address on behind a proxy", async () => {
    vi.stubEnv("TRUSTED_PROXY_COUNT", "1");
    expect(await sentAddress()).toBe("203.0.113.7");
  });

  it("does not pass an unverifiable address on without one", async () => {
    vi.stubEnv("TRUSTED_PROXY_COUNT", "");
    expect(await sentAddress()).toBeNull();
  });
});
