"use client";

import { Wrench } from "lucide-react";

import { Button } from "@/components/ui/button";
import type { PendingToolCall } from "@/lib/api/types";

/** The assistant is paused until the user allows or refuses the tools it wants to run. */
export function ToolApproval({
  calls,
  busy,
  onDecide,
}: {
  calls: PendingToolCall[];
  busy: boolean;
  onDecide: (approved: boolean) => void;
}) {
  return (
    <div
      role="group"
      aria-label="Tool approval"
      className="max-w-[75%] self-start rounded-lg border border-amber-300 bg-amber-50 p-4 text-sm dark:border-amber-800 dark:bg-amber-950/30"
    >
      <p className="mb-2 flex items-center gap-2 font-medium">
        <Wrench className="h-4 w-4" />
        The assistant wants to use {calls.length === 1 ? "a tool" : `${calls.length} tools`} to answer
      </p>
      <ul className="mb-3 space-y-2">
        {calls.map((call, index) => (
          <li key={call.id ?? index}>
            <span className="font-mono text-xs font-semibold">{call.name}</span>
            <pre className="mt-1 max-h-40 overflow-auto whitespace-pre-wrap break-words rounded bg-black/[0.06] p-2 font-mono text-xs dark:bg-white/10">
              {JSON.stringify(call.args, null, 2)}
            </pre>
          </li>
        ))}
      </ul>
      <div className="flex gap-2">
        <Button size="sm" loading={busy} onClick={() => onDecide(true)}>
          Allow
        </Button>
        <Button size="sm" variant="outline" disabled={busy} onClick={() => onDecide(false)}>
          Don&apos;t allow
        </Button>
      </div>
    </div>
  );
}
