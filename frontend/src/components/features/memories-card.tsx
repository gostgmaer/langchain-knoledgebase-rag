"use client";

import { Trash2 } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";

import { ConfirmDialog } from "@/components/shared/confirm-dialog";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import { useForgetMemory, useMemories } from "@/hooks/use-api";
import { formatDateTime } from "@/lib/utils";

export function MemoriesCard() {
  const { data, isLoading, isError, hasNextPage, isFetchingNextPage, fetchNextPage } = useMemories();
  const forget = useForgetMemory();
  // A memory id, "all", or null when nothing is being asked.
  const [asking, setAsking] = useState<string | null>(null);

  const memories = data?.pages.flatMap((page) => page.memories) ?? [];
  const total = data?.pages[0]?.total ?? 0;

  return (
    <Card>
      <CardHeader>
        <CardTitle>What the assistant remembers about you</CardTitle>
        <CardDescription>
          Learned from your chats in this workspace, to give better answers. It can learn something again when it comes
          up in a later chat.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        {isLoading && <Skeleton className="h-16 w-full" />}
        {isError && <p className="text-sm text-neutral-500">Could not load this list. Please try again later.</p>}
        {data && memories.length === 0 && <p className="text-sm text-neutral-500">Nothing yet.</p>}
        {memories.length > 0 && (
          <ul className="divide-y divide-neutral-200 dark:divide-neutral-800">
            {memories.map((memory) => (
              <li key={memory.id} className="flex items-start justify-between gap-3 py-2">
                <div className="min-w-0">
                  <p className="text-sm break-words">{memory.content}</p>
                  <p className="text-xs text-neutral-400">
                    {memory.type === "SUMMARY" ? "Summary of a chat, " : ""}
                    {formatDateTime(memory.updated_at)}
                  </p>
                </div>
                <Button variant="ghost" size="icon" aria-label="Forget this" onClick={() => setAsking(memory.id)}>
                  <Trash2 className="h-4 w-4" />
                </Button>
              </li>
            ))}
          </ul>
        )}
        <div className="flex gap-2">
          {hasNextPage && (
            <Button variant="outline" size="sm" loading={isFetchingNextPage} onClick={() => void fetchNextPage()}>
              Show more
            </Button>
          )}
          {memories.length > 0 && (
            <Button variant="outline" size="sm" onClick={() => setAsking("all")}>
              Forget everything
            </Button>
          )}
        </div>
      </CardContent>

      <ConfirmDialog
        open={asking !== null}
        title={asking === "all" ? "Forget everything about you?" : "Forget this?"}
        confirmLabel="Forget"
        onConfirm={async () => {
          await forget.mutateAsync(asking === "all" ? null : asking);
          toast.success("Forgotten.");
        }}
        onClose={() => setAsking(null)}
      >
        {asking === "all"
          ? `All ${total} entries are deleted for good. Your chats stay.`
          : "This entry is deleted for good. The chat it came from stays."}
      </ConfirmDialog>
    </Card>
  );
}
