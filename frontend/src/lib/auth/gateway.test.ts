import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// gateway.ts is `import "server-only"`-guarded (correctly — it's never meant to run in the
// browser); that guard throws outside Next.js's own react-server build condition, which plain
// vitest doesn't set. Stub it for this module-level unit test only.
vi.mock("server-only", () => ({}));

const { gatewayRefresh } = await import("./gateway");

const tokenResponse = (accessToken: string) => ({
  ok: true,
  json: async () => ({ success: true, data: { accessToken, refreshToken: "new-refresh" } }),
});

describe("gatewayRefresh", () => {
  let fetchMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("coalesces concurrent calls for the same refresh token into one gateway request", async () => {
    // A page load's GET /api/auth/session racing several GET /api/rag/* calls can all decide the
    // access token is expired at once and all read the same (still valid) refresh-token cookie
    // before any of them has written a new one back.
    let resolveFetch: (value: unknown) => void = () => {};
    fetchMock.mockImplementation(
      () => new Promise((resolve) => { resolveFetch = resolve; }),
    );

    const first = gatewayRefresh("same-refresh-token", "https://app.example.test");
    const second = gatewayRefresh("same-refresh-token", "https://app.example.test");

    expect(fetchMock).toHaveBeenCalledTimes(1);
    // The gateway takes the token from this cookie and ignores the body.
    expect(fetchMock.mock.calls[0][1].headers.Cookie).toBe("ea_refresh_token=same-refresh-token");

    resolveFetch(tokenResponse("access-1"));
    const [a, b] = await Promise.all([first, second]);

    expect(a.accessToken).toBe("access-1");
    expect(b.accessToken).toBe("access-1");
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("does not coalesce calls for different refresh tokens", async () => {
    fetchMock
      .mockResolvedValueOnce(tokenResponse("access-a"))
      .mockResolvedValueOnce(tokenResponse("access-b"));

    const [a, b] = await Promise.all([
      gatewayRefresh("token-a", "https://app.example.test"),
      gatewayRefresh("token-b", "https://app.example.test"),
    ]);

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(a.accessToken).toBe("access-a");
    expect(b.accessToken).toBe("access-b");
  });

  it("gives a request that still carries the old token the same new tokens", async () => {
    // IAM revokes the session when a refresh token is used twice.
    fetchMock.mockResolvedValue(tokenResponse("access-1"));

    await gatewayRefresh("late-token", "https://app.example.test");
    const late = await gatewayRefresh("late-token", "https://app.example.test");

    expect(late.accessToken).toBe("access-1");
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("tries again after a failed refresh", async () => {
    fetchMock.mockRejectedValueOnce(new Error("down")).mockResolvedValueOnce(tokenResponse("access-1"));

    await expect(gatewayRefresh("retry-token", "https://app.example.test")).rejects.toThrow();
    expect((await gatewayRefresh("retry-token", "https://app.example.test")).accessToken).toBe("access-1");
  });

  it("forgets the result after a minute", async () => {
    vi.useFakeTimers();
    fetchMock
      .mockResolvedValueOnce(tokenResponse("access-1"))
      .mockResolvedValueOnce(tokenResponse("access-2"));

    const first = await gatewayRefresh("settled-token", "https://app.example.test");
    await vi.advanceTimersByTimeAsync(60_000);
    const second = await gatewayRefresh("settled-token", "https://app.example.test");
    vi.useRealTimers();

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(first.accessToken).toBe("access-1");
    expect(second.accessToken).toBe("access-2");
  });
});
