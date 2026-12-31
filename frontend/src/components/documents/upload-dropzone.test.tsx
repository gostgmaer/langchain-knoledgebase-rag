import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";

import { UploadDropzone } from "./upload-dropzone";

vi.mock("@/hooks/use-api", () => ({
  useUploadDocument: () => ({ isPending: false, mutateAsync: async () => ({ upload_job_id: "job-1" }) }),
  useUploadJob: (id: string | null) => ({ data: id ? { status: "SUCCEEDED", file_name: "a.md" } : undefined }),
}));

let role = "customer";
vi.mock("@/lib/session", () => ({ useSession: () => ({ session: { role } }) }));

it.each([
  ["customer", false],
  ["tenant_admin", true],
  ["admin", true],
])("offers public access to administrators only (%s)", (current, offered) => {
  role = current;
  const { container } = render(
    <QueryClientProvider client={new QueryClient()}>
      <UploadDropzone />
    </QueryClientProvider>,
  );
  expect(container.querySelector('#doc-visibility option[value="public"]') !== null).toBe(offered);
});

it("reloads the document list once the upload has been ingested", async () => {
  const client = new QueryClient();
  const invalidate = vi.spyOn(client, "invalidateQueries");
  const { container } = render(
    <QueryClientProvider client={client}>
      <UploadDropzone />
    </QueryClientProvider>,
  );
  expect(invalidate).not.toHaveBeenCalled();

  fireEvent.change(container.querySelector("input[type=file]")!, { target: { files: [new File(["x"], "a.md")] } });

  await waitFor(() => expect(invalidate).toHaveBeenCalledWith({ queryKey: ["documents"] }));
});
