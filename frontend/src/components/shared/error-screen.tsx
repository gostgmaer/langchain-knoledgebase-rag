"use client";

import { LogoMark } from "@/components/brand/logo";
import { Button, buttonVariants } from "@/components/ui/button";

export function ErrorScreen({ error, retry }: { error: unknown; retry: () => void }) {
  // Matches the server's log entry; the message itself may hold internals, so it is not shown.
  const digest = error instanceof Error && "digest" in error ? String(error.digest) : null;

  return (
    <div className="flex min-h-[60vh] flex-1 items-center justify-center p-6">
      <div className="w-full max-w-sm text-center" role="alert">
        <span className="mb-4 inline-flex h-11 w-11 items-center justify-center rounded-xl bg-primary">
          <LogoMark className="h-6 w-6" />
        </span>
        <h1 className="text-2xl font-semibold tracking-tight">Something went wrong</h1>
        <p className="mt-2 text-sm text-neutral-500 dark:text-neutral-400">
          This page could not be shown. Try again; if it keeps happening, tell your administrator.
        </p>
        {digest && <p className="mt-2 font-mono text-xs text-neutral-400">Reference: {digest}</p>}
        <div className="mt-6 flex justify-center gap-2">
          <Button onClick={retry}>Try again</Button>
          {/* A full page load, so nothing of the broken state is kept. */}
          {/* eslint-disable-next-line @next/next/no-html-link-for-pages */}
          <a href="/" className={buttonVariants({ variant: "outline" })}>
            Go home
          </a>
        </div>
      </div>
    </div>
  );
}
