import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { ToolApproval } from "./tool-approval";

const calls = [{ id: "c1", name: "get_weather", args: { city: "Oslo" } }];

describe("ToolApproval", () => {
  it("shows which tool would run and with what input", () => {
    render(<ToolApproval calls={calls} busy={false} onDecide={() => {}} />);
    expect(screen.getByText("get_weather")).toBeInTheDocument();
    expect(screen.getByText(/Oslo/)).toBeInTheDocument();
  });

  it("reports the user's decision", async () => {
    const onDecide = vi.fn();
    render(<ToolApproval calls={calls} busy={false} onDecide={onDecide} />);
    await userEvent.click(screen.getByRole("button", { name: "Allow" }));
    await userEvent.click(screen.getByRole("button", { name: "Don't allow" }));
    expect(onDecide.mock.calls).toEqual([[true], [false]]);
  });

  it("cannot be answered twice while the first answer is being sent", () => {
    render(<ToolApproval calls={calls} busy onDecide={() => {}} />);
    for (const button of screen.getAllByRole("button")) expect(button).toBeDisabled();
  });
});
