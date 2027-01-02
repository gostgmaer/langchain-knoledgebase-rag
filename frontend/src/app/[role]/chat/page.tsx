"use client";

import { useQueryClient } from "@tanstack/react-query";
import { Send } from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { toast } from "sonner";

import { HistoryRail } from "@/components/chat/history-rail";
import { MessageBubble } from "@/components/chat/message-bubble";
import { ToolApproval } from "@/components/chat/tool-approval";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Select } from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import { useConversationHistory } from "@/hooks/use-conversation-history";
import { useChatAgents, useConversationMessages } from "@/hooks/use-api";
import { ApiError, streamChat } from "@/lib/api/client";
import { chat, conversations } from "@/lib/api/resources";
import type { ChatFilters, Message, PendingToolCall } from "@/lib/api/types";
import { useSession } from "@/lib/session";

function chatFilters(type: string, category: string, tags: string, sources: string): { filters?: ChatFilters } {
  const list = (value: string) => value.split(",").map((s) => s.trim()).filter(Boolean);
  const filters: ChatFilters = {
    ...(list(type).length && { document_types: list(type) }),
    ...(list(category).length && { categories: list(category) }),
    ...(list(tags).length && { tags: list(tags) }),
    ...(list(sources).length && { sources: list(sources) }),
  };
  return Object.keys(filters).length ? { filters } : {};
}

function newId(): string {
  return crypto.randomUUID();
}

export default function ChatPage() {
  const { session } = useSession();
  const queryClient = useQueryClient();
  const history = useConversationHistory();
  const { entries } = history;
  const { data: agents } = useChatAgents();
  const [agentId, setAgentId] = useState("");
  const [conversationId, setConversationId] = useState<string>(() => newId());
  const [draft, setDraft] = useState("");
  const [pendingUser, setPendingUser] = useState<string | null>(null);
  const [pendingAssistant, setPendingAssistant] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const [approval, setApproval] = useState<{ conversationId: string; calls: PendingToolCall[] } | null>(null);
  // Kept with its conversation, so looking at another one meanwhile neither shows nor loses it.
  const pendingCalls = approval?.conversationId === conversationId ? approval.calls : null;
  const [filterType, setFilterType] = useState("");
  const [filterCategory, setFilterCategory] = useState("");
  const [filterTags, setFilterTags] = useState("");
  const [filterSources, setFilterSources] = useState("");
  const scrollRef = useRef<HTMLDivElement>(null);

  const { data } = useConversationMessages(conversationId);
  const messages: Message[] = useMemo(() => data?.messages ?? [], [data]);

  useEffect(() => {
    scrollRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, pendingUser, pendingAssistant, pendingCalls]);

  async function handleSend() {
    const text = draft.trim();
    if (!text || !session || sending || pendingCalls) return;

    setDraft("");
    setSending(true);
    // Rendered immediately below, before the request even starts — the
    // real message only exists in `messages` once the server-fetched
    // history refetches in the `finally` block below, which previously
    // meant the user's own message stayed invisible for the entire
    // duration of the assistant's reply.
    setPendingUser(text);
    setPendingAssistant("");
    history.start(conversationId, text);

    try {
      await streamChat(
        {
          message: text,
          conversation_id: conversationId,
          // Only counts for the first message; a chat keeps its agent.
          ...(messages.length === 0 && agentId && { agent_id: agentId }),
          ...chatFilters(filterType, filterCategory, filterTags, filterSources),
        },
        { tenantId: session.tenantId, userId: session.userId },
        (event) => {
          if (event.type === "token" && typeof event.content === "string") {
            setPendingAssistant((prev) => (prev ?? "") + event.content);
          }
          if (event.type === "interrupt" && Array.isArray(event.tool_calls)) {
            setApproval({ conversationId, calls: event.tool_calls as PendingToolCall[] });
          }
          if (event.type === "error") {
            toast.error(typeof event.message === "string" ? event.message : "The answer could not be completed.");
          }
        },
      );
    } catch (err) {
      // ApiError carries the server's own message (for example "not a member of any workspace",
      // or the provider-unavailable text); only fall back to the generic hint for network failures.
      toast.error(err instanceof ApiError ? err.message : "Chat request failed — is the backend running?");
    } finally {
      setSending(false);
      await refreshMessages();
      setPendingUser(null);
      setPendingAssistant(null);
      void history.refresh();
    }
  }

  async function refreshMessages() {
    // Explicit fetch + setQueryData rather than invalidateQueries/
    // refetchQueries: both only refetch queries React Query
    // considers "active" at the exact moment they're called, which
    // this one intermittently wasn't, leaving the just-sent
    // exchange invisible until the next full remount. A direct
    // fetch has no such condition to race.
    if (!session) return;
    try {
      const fresh = await conversations.messages(
        { tenantId: session.tenantId, userId: session.userId },
        conversationId,
      );
      queryClient.setQueryData(["conversation-messages", session.tenantId, conversationId], fresh);
    } catch {
      // Best-effort refresh — the next natural fetch will catch up.
    }
  }

  async function handleDecision(approved: boolean) {
    if (!session || sending) return;
    setSending(true);
    try {
      const result = await chat.resume(
        { tenantId: session.tenantId, userId: session.userId },
        conversationId,
        approved,
      );
      // The assistant may ask for another tool before it can answer.
      const next = result.pending_approval?.tool_calls;
      setApproval(next?.length ? { conversationId, calls: next } : null);
    } catch (err) {
      // 409: already answered (another tab, or the first click went through after all).
      if (err instanceof ApiError && err.status === 409) setApproval(null);
      toast.error(err instanceof ApiError ? err.message : "Could not send your decision. Please try again.");
    } finally {
      await refreshMessages();
      setSending(false);
    }
  }

  function handleSelectConversation(id: string) {
    setConversationId(id);
    setPendingUser(null);
    setPendingAssistant(null);
  }

  function handleNewChat() {
    setConversationId(newId());
    setPendingUser(null);
    setPendingAssistant(null);
  }

  async function handleDelete(id: string) {
    await history.remove(id);
    if (id === conversationId) handleNewChat();
    toast.success("Chat deleted.");
  }

  const isNew = messages.length === 0 && pendingUser === null && !entries.some((e) => e.id === conversationId);

  return (
    <div className="flex h-full flex-col md:flex-row">
      <HistoryRail
        entries={entries}
        activeId={conversationId}
        onSelect={handleSelectConversation}
        onNew={handleNewChat}
        onDelete={handleDelete}
        hasMore={history.hasMore}
        loadingMore={history.loadingMore}
        onLoadMore={() => void history.loadMore()}
      />

      <div className="flex min-h-0 min-w-0 flex-1 flex-col pt-3 md:pt-0 md:pl-6">
        <div className="mb-3">
          <h1 className="text-xl font-semibold tracking-tight">Chat</h1>
          <p className="truncate text-sm text-neutral-500">
            {entries.find((e) => e.id === conversationId)?.preview ?? "New conversation"}
          </p>
          {isNew && agents && agents.length > 1 && (
            <label className="mt-2 flex items-center gap-2 text-sm text-neutral-500">
              Chat with
              <Select className="h-8 w-56" value={agentId} onChange={(e) => setAgentId(e.target.value)}>
                {agents.map((a) => (
                  <option key={a.id} value={a.is_default ? "" : a.id}>
                    {a.is_default && a.name === "default" ? "Standard assistant" : a.name}
                  </option>
                ))}
              </Select>
            </label>
          )}
        </div>

        <div className="flex flex-1 flex-col gap-3 overflow-y-auto rounded-lg border border-neutral-200 bg-neutral-50/50 p-4 dark:border-neutral-800 dark:bg-neutral-900/30">
          {messages.length === 0 && !pendingCalls && pendingUser === null && pendingAssistant === null && (
            <p className="m-auto text-sm text-neutral-400">Say something to get started.</p>
          )}
          {messages.map((message) => (
            <MessageBubble key={message.id} message={message} />
          ))}
          {pendingUser !== null && (
            <MessageBubble
              message={{
                id: "pending-user",
                conversation_id: conversationId,
                role: "USER",
                content: pendingUser,
                created_at: new Date().toISOString(),
              }}
            />
          )}
          {pendingAssistant !== null && (
            <MessageBubble
              message={{
                id: "pending",
                conversation_id: conversationId,
                role: "ASSISTANT",
                content: pendingAssistant,
                created_at: new Date().toISOString(),
              }}
              pending
            />
          )}
          {pendingCalls && pendingUser === null && (
            <ToolApproval calls={pendingCalls} busy={sending} onDecide={handleDecision} />
          )}
          <div ref={scrollRef} />
        </div>

        <details className="mt-3 text-xs text-neutral-500">
          <summary className="cursor-pointer select-none">
            Limit answers to documents…
            {(filterType || filterCategory || filterTags || filterSources) && <span className="ml-1 text-neutral-900 dark:text-neutral-100">(filters on)</span>}
          </summary>
          <div className="mt-2 flex flex-wrap gap-2">
            <Input className="h-8 w-36 text-xs" placeholder="type, e.g. policy" value={filterType} onChange={(e) => setFilterType(e.target.value)} aria-label="Document type filter" />
            <Input className="h-8 w-36 text-xs" placeholder="category, e.g. hr" value={filterCategory} onChange={(e) => setFilterCategory(e.target.value)} aria-label="Category filter" />
            <Input className="h-8 w-40 text-xs" placeholder="tags (all required)" value={filterTags} onChange={(e) => setFilterTags(e.target.value)} aria-label="Tags filter" />
            <Input className="h-8 w-44 text-xs" placeholder="sources: confluence, web, upload" value={filterSources} onChange={(e) => setFilterSources(e.target.value)} aria-label="Sources filter" />
          </div>
        </details>

        <form
          className="mt-3 flex gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            handleSend();
          }}
        >
          <Textarea
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey) {
                e.preventDefault();
                handleSend();
              }
            }}
            placeholder="Ask anything… (Enter to send, Shift+Enter for a new line)"
            className="min-h-12"
          />
          <Button type="submit" loading={sending} disabled={!draft.trim() || !!pendingCalls}>
            <Send className="h-4 w-4" />
            Send
          </Button>
        </form>
      </div>
    </div>
  );
}
