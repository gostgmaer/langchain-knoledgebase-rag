"use client";

import { useInfiniteQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useMemo, useState } from "react";

import { ApiError } from "@/lib/api/client";
import { conversations } from "@/lib/api/resources";
import { useSession } from "@/lib/session";

export interface ConversationHistoryEntry {
  id: string;
  preview: string;
  updatedAt: string;
}

/**
 * The caller's own chats, kept by the server so they are the same on every device. A chat that was just
 * started is shown at once, before the server knows it.
 */
export function useConversationHistory() {
  const { session } = useSession();
  const queryClient = useQueryClient();
  const tenantId = session?.tenantId;
  const userId = session?.userId;
  const queryKey = useMemo(() => ["conversations", tenantId, userId], [tenantId, userId]);
  const [started, setStarted] = useState<ConversationHistoryEntry[]>([]);

  const { data, hasNextPage, isFetchingNextPage, fetchNextPage } = useInfiniteQuery({
    queryKey,
    queryFn: ({ pageParam }) => conversations.list({ tenantId: tenantId!, userId: userId! }, pageParam),
    initialPageParam: 0,
    getNextPageParam: (last) => (last.offset + last.limit < last.total ? last.offset + last.limit : undefined),
    enabled: !!tenantId && !!userId,
  });

  // Earlier versions kept the list, with the first words of every chat, in this browser.
  useEffect(() => {
    try {
      window.localStorage.removeItem(`rag-console-conversations-${tenantId}-${userId}`);
    } catch {
      // Storage unavailable: nothing was kept there either.
    }
  }, [tenantId, userId]);

  const entries = useMemo(() => {
    const seen = new Map<string, ConversationHistoryEntry>();
    for (const page of data?.pages ?? []) {
      for (const c of page.conversations) {
        if (!seen.has(c.id)) seen.set(c.id, { id: c.id, preview: c.title, updatedAt: c.updated_at });
      }
    }
    return [...started.filter((e) => !seen.has(e.id)), ...seen.values()];
  }, [data, started]);

  /** Shows a chat in the list while its message is being sent. */
  const start = useCallback((id: string, preview: string) => {
    setStarted((current) =>
      current.some((e) => e.id === id) ? current : [{ id, preview, updatedAt: new Date().toISOString() }, ...current],
    );
  }, []);

  /** Takes over the server's list, after a message was sent or refused. */
  const refresh = useCallback(async () => {
    await queryClient.invalidateQueries({ queryKey });
    setStarted([]);
  }, [queryClient, queryKey]);

  const remove = useCallback(
    async (id: string) => {
      if (!tenantId || !userId) return;
      try {
        await conversations.remove({ tenantId, userId }, id);
      } catch (err) {
        // Already gone, for example deleted on another device.
        if (!(err instanceof ApiError && err.status === 404)) throw err;
      }
      queryClient.removeQueries({ queryKey: ["conversation-messages", tenantId, id] });
      await refresh();
    },
    [queryClient, refresh, tenantId, userId],
  );

  return { entries, start, refresh, remove, hasMore: !!hasNextPage, loadingMore: isFetchingNextPage, loadMore: fetchNextPage };
}
