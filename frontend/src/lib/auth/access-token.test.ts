import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("server-only", () => ({}));

const { validAccessToken } = await import("./access-token");
const { ACCESS_COOKIE, REFRESH_COOKIE } = await import("./cookies");

const jwt = (secondsLeft: number) =>
  `e30.${Buffer.from(JSON.stringify({ sub: "u", exp: Math.floor(Date.now() / 1000) + secondsLeft })).toString("base64url")}.x`;

function store(initial: Record<string, string>) {
  const values = new Map(Object.entries(initial));
  const set = vi.fn((name: string, value: string) => void values.set(name, value));
  return {
    values,
    set,
    get: (name: string) => (values.has(name) ? { name, value: values.get(name) } : undefined),
    delete: ({ name }: { name: string }) => void values.delete(name),
  };
}
const request = { url: "http://0.0.0.0:3000/", headers: new Headers({ host: "app.example.test" }) } as Request;
const run = (s: ReturnType<typeof store>) => validAccessToken(request, s as never);

describe("validAccessToken", () => {
  const fetchMock = vi.fn();
  beforeEach(() => vi.stubGlobal("fetch", fetchMock.mockReset()));
  afterEach(() => vi.unstubAllGlobals());

  it("uses a token that is still valid", async () => {
    const token = jwt(600);
    expect(await run(store({ [ACCESS_COOKIE]: token }))).toBe(token);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it.each([["expired", { [ACCESS_COOKIE]: jwt(-1) }], ["gone", {}]])(
    "renews the session when the access token is %s",
    async (name, cookies) => {
      const data = { accessToken: jwt(900), refreshToken: "next", accessExpiresIn: 900, refreshExpiresIn: 604800 };
      fetchMock.mockResolvedValue({ ok: true, json: async () => ({ data }) });
      const s = store({ ...cookies, [REFRESH_COOKIE]: `refresh-${name}` });

      expect(await run(s)).toBe(data.accessToken);
      expect(s.values.get(REFRESH_COOKIE)).toBe("next");
      // The access cookie has to outlive its token, or the browser drops it and nothing renews.
      expect(s.set).toHaveBeenCalledWith(ACCESS_COOKIE, data.accessToken, expect.objectContaining({ maxAge: 604800 }));
    },
  );

  it("signs out when the refresh token is refused", async () => {
    fetchMock.mockResolvedValue({ ok: false, status: 401, json: async () => ({}) });
    const s = store({ [REFRESH_COOKIE]: "revoked" });
    expect(await run(s)).toBeNull();
    expect(s.values.size).toBe(0);
  });

  it("keeps the session when the gateway is down", async () => {
    fetchMock.mockRejectedValue(new Error("down"));
    const s = store({ [REFRESH_COOKIE]: "still-good" });
    await expect(run(s)).rejects.toThrow();
    expect(s.values.get(REFRESH_COOKIE)).toBe("still-good");
  });
});
