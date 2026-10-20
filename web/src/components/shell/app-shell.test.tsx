import { screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { makeAppSettings, makeReviewItem, page } from "@/test/fixtures";
import { mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { AppShell } from "./app-shell";

const navigation = vi.hoisted(() => ({ pathname: "/jobs/123", push: vi.fn() }));

vi.mock("next/navigation", () => ({
  usePathname: () => navigation.pathname,
  useRouter: () => ({ push: navigation.push }),
}));

describe("AppShell", () => {
  beforeEach(() => navigation.push.mockReset());

  it("marks the current section in the nav", () => {
    renderWithProviders(<AppShell>content</AppShell>);
    const current = screen.getAllByRole("link", { current: "page" });
    expect(current.length).toBeGreaterThan(0);
    for (const link of current) expect(link).toHaveTextContent("Jobs");
  });

  it("shows how many items wait for review", async () => {
    server.use(
      mockApi.get("/api/review-items", () => page([makeReviewItem()], { total: 7, limit: 1 })),
    );
    renderWithProviders(<AppShell>content</AppShell>);
    expect(await screen.findByRole("link", { name: "7 pending review" })).toHaveAttribute(
      "href",
      "/review",
    );
  });

  it("says so when running the demo", async () => {
    server.use(mockApi.get("/api/settings", () => makeAppSettings({ demo: true })));
    renderWithProviders(<AppShell>content</AppShell>);
    expect(await screen.findByText(/Demo mode/)).toBeVisible();
  });

  it("shows no demo banner on a real install", async () => {
    renderWithProviders(<AppShell>content</AppShell>);
    expect(await screen.findByRole("link", { name: /pending review/ })).toBeVisible();
    expect(screen.queryByText(/Demo mode/)).not.toBeInTheDocument();
  });

  it("navigates with g-prefixed shortcuts but not while typing", async () => {
    const { user } = renderWithProviders(
      <AppShell>
        <input aria-label="Search" />
      </AppShell>,
    );

    await user.keyboard("gr");
    expect(navigation.push).toHaveBeenCalledWith("/review");

    navigation.push.mockReset();
    await user.click(screen.getByLabelText("Search"));
    await user.keyboard("go");
    expect(navigation.push).not.toHaveBeenCalled();
  });
});
