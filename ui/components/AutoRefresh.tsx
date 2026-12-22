"use client";

import { useRouter } from "next/navigation";
import { useEffect, useTransition } from "react";

/** Reloads the server-rendered data every `seconds` while the tab is visible, and on demand. */
export function AutoRefresh({ seconds = 15 }: { seconds?: number }) {
  const router = useRouter();
  const [pending, startTransition] = useTransition();
  useEffect(() => {
    const timer = setInterval(() => {
      if (!document.hidden) startTransition(() => router.refresh());
    }, seconds * 1000);
    return () => clearInterval(timer);
  }, [router, seconds]);
  return (
    <button type="button" aria-busy={pending} onClick={() => startTransition(() => router.refresh())}>
      Refresh
    </button>
  );
}
