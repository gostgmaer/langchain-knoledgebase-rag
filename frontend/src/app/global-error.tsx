"use client";

import { useEffect } from "react";

import { ErrorScreen } from "@/components/shared/error-screen";

import "./globals.css";

/** Replaces the root layout when that itself fails, so it brings its own document and styles. */
export default function GlobalError({ error, retry }: { error: unknown; retry: () => void }) {
  useEffect(() => console.error(error), [error]);
  return (
    <html lang="en" className="h-full antialiased">
      <body className="flex min-h-full flex-col bg-neutral-50 font-sans text-neutral-900">
        <title>Something went wrong</title>
        <ErrorScreen error={error} retry={retry} />
      </body>
    </html>
  );
}
