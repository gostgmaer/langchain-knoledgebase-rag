import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { ModelProfilesView } from "./model-profiles-view";

const role = vi.hoisted(() => ({ current: "admin" }));

vi.mock("@/lib/session", () => ({ useSession: () => ({ session: { role: role.current } }) }));
vi.mock("@/hooks/use-api", () => ({
  useCreateModelProfile: () => ({}),
  useUpdateModelProfile: () => ({}),
  useModelProfiles: () => ({
    isLoading: false,
    data: {
      model_profiles: [
        { id: "1", name: "Main", provider: "GOOGLE", model: "gemini", context_window: 32000, status: "ACTIVE" },
      ],
    },
  }),
}));

describe("ModelProfilesView", () => {
  beforeEach(() => {
    role.current = "admin";
  });

  it("lets a platform admin change profiles", () => {
    render(<ModelProfilesView />);
    expect(screen.getAllByRole("button").map((b) => b.textContent)).toEqual(["New model profile", "Edit", "Disable"]);
  });

  it("is read-only for a tenant admin", () => {
    role.current = "tenant_admin";
    render(<ModelProfilesView />);
    expect(screen.getByText("Main")).toBeInTheDocument();
    expect(screen.queryAllByRole("button")).toEqual([]);
  });
});
