import { act, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  FAST_INTERVAL_MS,
  FAST_PHASE_MS,
  GIVE_UP_MS,
  SLOW_INTERVAL_MS,
  StatusPoller,
} from "@/components/documents/status-poller";

const refresh = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({ useRouter: () => ({ refresh }) }));

function setHidden(hidden: boolean) {
  Object.defineProperty(document, "visibilityState", { configurable: true, value: hidden ? "hidden" : "visible" });
  document.dispatchEvent(new Event("visibilitychange"));
}

/** Advances in small steps, so each poll's next timer (set after a re-render) runs too. */
async function advance(ms: number) {
  const step = 500;
  for (let left = ms; left > 0; left -= step) {
    await act(async () => {
      vi.advanceTimersByTime(Math.min(step, left));
    });
  }
}

beforeEach(() => {
  vi.useFakeTimers();
  refresh.mockReset();
  setHidden(false);
});

afterEach(() => {
  vi.useRealTimers();
});

const props = { statusText: "Being read", checkAgainHref: "/app/documents/d?org=o" };

describe("StatusPoller", () => {
  it("polls every 2 s for the first 30 s, then every 5 s", async () => {
    render(<StatusPoller active {...props} />);

    await advance(FAST_INTERVAL_MS - 500);
    expect(refresh).toHaveBeenCalledTimes(0);
    await advance(500);
    expect(refresh).toHaveBeenCalledTimes(1);
    await advance(FAST_PHASE_MS - FAST_INTERVAL_MS);
    expect(refresh).toHaveBeenCalledTimes(FAST_PHASE_MS / FAST_INTERVAL_MS);

    const before = refresh.mock.calls.length;
    await advance(SLOW_INTERVAL_MS - 500);
    expect(refresh).toHaveBeenCalledTimes(before);
    await advance(500);
    expect(refresh).toHaveBeenCalledTimes(before + 1);
  });

  it("schedules nothing at a final state", async () => {
    render(<StatusPoller active={false} {...props} statusText="Read" />);
    await advance(GIVE_UP_MS * 2);
    expect(refresh).not.toHaveBeenCalled();
    expect(screen.queryByText("Check again")).toBeNull();
  });

  it("stops when the status becomes final", async () => {
    const { rerender } = render(<StatusPoller active {...props} />);
    await advance(FAST_INTERVAL_MS);
    expect(refresh).toHaveBeenCalledTimes(1);

    rerender(<StatusPoller active={false} {...props} statusText="Couldn't be read" />);
    await advance(GIVE_UP_MS);

    expect(refresh).toHaveBeenCalledTimes(1);
  });

  it("gives up after 10 minutes with a Check again link", async () => {
    render(<StatusPoller active {...props} />);

    await advance(GIVE_UP_MS + SLOW_INTERVAL_MS);
    const calls = refresh.mock.calls.length;
    await advance(GIVE_UP_MS);

    expect(refresh).toHaveBeenCalledTimes(calls);
    expect(screen.getByText(/Not finished yet\./)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Check again" })).toHaveAttribute("href", props.checkAgainHref);
  });

  it("pauses while the tab is hidden and polls once it is back", async () => {
    render(<StatusPoller active {...props} />);
    setHidden(true);

    await advance(FAST_INTERVAL_MS * 10);
    expect(refresh).not.toHaveBeenCalled();

    await act(async () => setHidden(false));
    expect(refresh).toHaveBeenCalledTimes(1);
  });

  it("announces a status change once, not the first status or an unchanged poll", async () => {
    const { rerender } = render(<StatusPoller active {...props} />);
    const region = screen.getByRole("status");
    expect(region).toHaveTextContent("");

    await advance(FAST_INTERVAL_MS);
    rerender(<StatusPoller active {...props} />);
    expect(region).toHaveTextContent("");

    rerender(<StatusPoller active={false} {...props} statusText="Read" />);
    expect(region).toHaveTextContent("Read");
  });
});
