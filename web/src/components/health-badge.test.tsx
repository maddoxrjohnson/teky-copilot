import { render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { HealthBadge } from "./health-badge";

function mockFetch(body: unknown, status = 200) {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue({ ok: status < 400, status, json: async () => body }),
  );
}

describe("HealthBadge", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("shows the api version when healthy", async () => {
    mockFetch({ status: "ok", version: "0.1.0", database: true });
    render(<HealthBadge />);
    expect(await screen.findByText("api 0.1.0")).toBeInTheDocument();
  });

  it("flags a degraded database", async () => {
    mockFetch({ status: "degraded", version: "0.1.0", database: false }, 503);
    render(<HealthBadge />);
    expect(await screen.findByText("database down")).toBeInTheDocument();
  });

  it("handles the api being offline", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("fetch failed")));
    render(<HealthBadge />);
    expect(await screen.findByText("api unreachable")).toBeInTheDocument();
  });
});
