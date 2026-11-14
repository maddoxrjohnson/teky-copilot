import { screen, waitFor } from "@testing-library/react";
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

  it("asks to reconnect once Gmail access has lapsed", async () => {
    const gmail = { ...makeAppSettings().gmail, expired: true };
    server.use(mockApi.get("/api/settings", () => makeAppSettings({ gmail })));
    renderWithProviders(<AppShell>content</AppShell>);
    const banner = await screen.findByText(/Gmail access lapsed/);
    expect(banner.parentElement).toHaveTextContent("until you reconnect");
    expect(screen.getByRole("link", { name: "Reconnect Gmail" })).toBeVisible();
  });

  it("warns a day before Gmail access expires", async () => {
    const gmail = {
      ...makeAppSettings().gmail,
      expires_at: new Date(Date.now() + 5 * 3_600_000).toISOString(),
      expires_soon: true,
    };
    server.use(mockApi.get("/api/settings", () => makeAppSettings({ gmail })));
    renderWithProviders(<AppShell>content</AppShell>);
    expect(await screen.findByText("Gmail access expires in 5 hours")).toBeVisible();
  });

  it("says nothing about Gmail while the connection is fine", async () => {
    renderWithProviders(<AppShell>content</AppShell>);
    expect(await screen.findByRole("link", { name: /pending review/ })).toBeVisible();
    expect(screen.queryByText(/Gmail access/)).not.toBeInTheDocument();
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

  it("shows Outreach in the nav by default", async () => {
    renderWithProviders(<AppShell>content</AppShell>);
    expect(await screen.findByRole("link", { name: /pending review/ })).toBeVisible();
    expect(screen.getAllByRole("link", { name: /Outreach/ }).length).toBeGreaterThan(0);
  });

  it("leaves Outreach out of the nav and its shortcut when outreach is off", async () => {
    server.use(mockApi.get("/api/settings", () => makeAppSettings({ outreach_enabled: false })));
    const { user } = renderWithProviders(<AppShell>content</AppShell>);
    await waitFor(() =>
      expect(screen.queryByRole("link", { name: /Outreach/ })).not.toBeInTheDocument(),
    );

    await user.keyboard("go");
    expect(navigation.push).not.toHaveBeenCalled();
    await user.keyboard("gj");
    expect(navigation.push).toHaveBeenCalledWith("/jobs");
  });
});
