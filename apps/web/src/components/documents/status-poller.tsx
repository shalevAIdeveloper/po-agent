"use client";

import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";

// M1 PR 15 (Q-PR15-6): re-render the server page while a document is being read. No
// new API surface and no token here: router.refresh() re-runs the server component.
export const FAST_INTERVAL_MS = 2_000;
export const FAST_PHASE_MS = 30_000;
export const SLOW_INTERVAL_MS = 5_000;
export const GIVE_UP_MS = 10 * 60_000;

export function StatusPoller({
  active,
  statusText,
  checkAgainHref,
}: {
  /** False at a final state (read, failed, paused): nothing is scheduled. */
  active: boolean;
  /** The current status in words, announced once when it changes. */
  statusText: string;
  checkAgainHref: string;
}) {
  const router = useRouter();
  const startedAt = useRef<number | null>(null);
  const [gaveUp, setGaveUp] = useState(false);
  const [tick, setTick] = useState(0);
  const firstText = useRef(statusText);
  const [announcement, setAnnouncement] = useState("");

  useEffect(() => {
    // Only a change is announced, never the first render or an unchanged poll.
    if (statusText !== firstText.current) {
      firstText.current = statusText;
      setAnnouncement(statusText);
    }
  }, [statusText]);

  useEffect(() => {
    if (!active || gaveUp) return;
    startedAt.current ??= Date.now();
    const elapsed = Date.now() - startedAt.current;
    if (elapsed >= GIVE_UP_MS) {
      setGaveUp(true);
      return;
    }
    const delay = elapsed < FAST_PHASE_MS ? FAST_INTERVAL_MS : SLOW_INTERVAL_MS;
    const poll = () => {
      router.refresh();
      setTick((value) => value + 1);
    };
    // Paused while hidden: wait for the tab to come back, then poll at once.
    const resume = () => {
      if (document.visibilityState !== "hidden") {
        document.removeEventListener("visibilitychange", resume);
        poll();
      }
    };
    const timer = setTimeout(() => {
      if (document.visibilityState === "hidden") {
        document.addEventListener("visibilitychange", resume);
      } else {
        poll();
      }
    }, delay);
    return () => {
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", resume);
    };
  }, [active, gaveUp, tick, router]);

  return (
    <>
      <p role="status" aria-live="polite" className="sr-only">
        {announcement}
      </p>
      {active && gaveUp ? (
        <p className="text-sm text-muted-foreground">
          Not finished yet.{" "}
          <a href={checkAgainHref} className="rounded-sm font-medium text-primary underline-offset-4 hover:underline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring">
            Check again
          </a>
        </p>
      ) : null}
    </>
  );
}
