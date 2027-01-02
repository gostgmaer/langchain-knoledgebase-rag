import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { HistoryRail } from "./history-rail";

const entries = [{ id: "c1", preview: "Where is my order?", updatedAt: "2027-01-01T10:00:00Z" }];
const common = { entries, activeId: "", onSelect: () => {}, onNew: () => {} };

describe("HistoryRail", () => {
  it("deletes a chat only after the person confirms", async () => {
    const onDelete = vi.fn().mockResolvedValue(undefined);
    render(<HistoryRail {...common} onDelete={onDelete} />);

    await userEvent.click(screen.getByRole("button", { name: /^Delete chat: / }));
    expect(screen.getByRole("dialog")).toHaveTextContent("cannot be undone");
    await userEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onDelete).not.toHaveBeenCalled();

    await userEvent.click(screen.getByRole("button", { name: /^Delete chat: / }));
    await userEvent.click(screen.getByRole("button", { name: "Delete chat" }));
    expect(onDelete).toHaveBeenCalledWith("c1");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });

  it("keeps the question open when deleting failed", async () => {
    render(<HistoryRail {...common} onDelete={() => Promise.reject(new Error("still answering"))} />);
    await userEvent.click(screen.getByRole("button", { name: /^Delete chat: / }));
    await userEvent.click(screen.getByRole("button", { name: "Delete chat" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Delete chat" })).toBeEnabled());
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("offers older chats when there are more", async () => {
    const onLoadMore = vi.fn();
    render(<HistoryRail {...common} onDelete={vi.fn()} hasMore onLoadMore={onLoadMore} />);
    await userEvent.click(screen.getByRole("button", { name: "Show older chats" }));
    expect(onLoadMore).toHaveBeenCalled();
  });
});
