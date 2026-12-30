import { render, screen } from "@testing-library/react";
import { FileText, LayoutDashboard } from "lucide-react";
import { expect, it, vi } from "vitest";

import { Sidebar } from "./sidebar";

let pathname = "";
vi.mock("next/navigation", () => ({ usePathname: () => pathname }));

const items = [
  { href: "/admin", label: "Dashboard", icon: LayoutDashboard },
  { href: "/admin/documents", label: "Documents", icon: FileText },
];
const highlighted = () =>
  screen.getAllByRole("link").filter((l) => l.className.includes("bg-primary")).map((l) => l.textContent);

it.each([
  ["/admin", ["Dashboard"]],
  ["/admin/documents", ["Documents"]],
  ["/admin/documents/123", ["Documents"]],
])("highlights only the current page at %s", (path, expected) => {
  pathname = path;
  render(<Sidebar items={items} homeHref="/admin" />);
  expect(highlighted()).toEqual(expected);
});
