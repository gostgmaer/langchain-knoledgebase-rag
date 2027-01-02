import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { useConversationHistory } from "./use-conversation-history";

const api = vi.hoisted(() => ({ list: vi.fn(), remove: vi.fn() }));
const session = { tenantId: "t", userId: "u" };

vi.mock("@/lib/session", () => ({ useSession: () => ({ session }) }));
vi.mock("@/lib/api/resources", () => ({ conversations: api }));

const page = (ids: string[], offset = 0, total = ids.length) => ({
  total,
  limit: 50,
  offset,
  conversations: ids.map((id) => ({ id, agent_id: "a", title: `Chat ${id}`, updated_at: "2027-01-01T10:00:00Z" })),
});

function setup() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return renderHook(() => useConversationHistory(), { wrapper });
}

describe("useConversationHistory", () => {
  beforeEach(() => vi.resetAllMocks());

  it("lists the server's chats and forgets the list older versions kept in the browser", async () => {
    localStorage.setItem("rag-console-conversations-t-u", "[]");
    api.list.mockResolvedValue(page(["1", "2"]));
    const { result } = setup();
    await waitFor(() => expect(result.current.entries.map((e) => e.preview)).toEqual(["Chat 1", "Chat 2"]));
    expect(localStorage.getItem("rag-console-conversations-t-u")).toBeNull();
  });

  it("shows a new chat at once, and drops it when the server refused it", async () => {
    api.list.mockResolvedValue(page(["1"]));
    const { result } = setup();
    await waitFor(() => expect(result.current.entries).toHaveLength(1));
    act(() => result.current.start("new", "Hello"));
    expect(result.current.entries.map((e) => e.id)).toEqual(["new", "1"]);
    await act(() => result.current.refresh());
    expect(result.current.entries.map((e) => e.id)).toEqual(["1"]);
  });

  it("loads older pages without showing a chat twice", async () => {
    api.list.mockImplementation(async (_: unknown, offset: number) =>
      offset === 0 ? page(["1", "2"], 0, 60) : page(["2", "3"], 50, 60),
    );
    const { result } = setup();
    await waitFor(() => expect(result.current.hasMore).toBe(true));
    await act(async () => void (await result.current.loadMore()));
    await waitFor(() => expect(result.current.entries.map((e) => e.id)).toEqual(["1", "2", "3"]));
    expect(result.current.hasMore).toBe(false);
  });
});
