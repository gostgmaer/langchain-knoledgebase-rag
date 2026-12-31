import { describe, expect, it } from "vitest";

import config from "./next.config";

describe("next.config headers", () => {
  it("does not let another site show the app in a frame", async () => {
    const [rule] = await config.headers!();
    const headers = Object.fromEntries(rule.headers.map((h) => [h.key, h.value]));
    expect(rule.source).toBe("/:path*");
    expect(headers["Content-Security-Policy"]).toContain("frame-ancestors 'none'");
    expect(headers["X-Frame-Options"]).toBe("DENY");
  });
});
