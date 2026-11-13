import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { makeAppSettings } from "@/test/fixtures";
import { mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { GmailBanner } from "./gmail-banner";

// The server's public address, which can differ from the one the dashboard calls.
const CONNECT = "https://teky.example.com/api/gmail/connect";
const connected = { ...makeAppSettings().gmail, connect_url: CONNECT };

describe("GmailBanner", () => {
  it("offers to reconnect once Gmail access has lapsed", async () => {
    server.use(
      mockApi.get("/api/settings", () =>
        makeAppSettings({ gmail: { ...connected, expired: true } }),
      ),
    );
    renderWithProviders(<GmailBanner />);

    expect(await screen.findByRole("link", { name: "Reconnect Gmail" })).toHaveAttribute(
      "href",
      CONNECT,
    );
    const banner = screen.getByRole("status");
    expect(banner).toHaveTextContent("Gmail access lapsed");
    expect(banner).toHaveTextContent("can’t read job alerts");
    expect(banner).not.toHaveTextContent("teky auth gmail");
  });

  it("leaves job alerts out when they aren't read", async () => {
    server.use(
      mockApi.get("/api/settings", () =>
        makeAppSettings({ alert_emails: false, gmail: { ...connected, expired: true } }),
      ),
    );
    renderWithProviders(<GmailBanner />);

    const banner = await screen.findByRole("status");
    expect(banner).toHaveTextContent("can’t read confirmations and security codes");
    expect(banner).not.toHaveTextContent(/alert/);
  });

  it("offers to reconnect a day before access expires", async () => {
    const gmail = {
      ...connected,
      expires_at: new Date(Date.now() + 5 * 3_600_000).toISOString(),
      expires_soon: true,
    };
    server.use(mockApi.get("/api/settings", () => makeAppSettings({ gmail })));
    renderWithProviders(<GmailBanner />);

    expect(await screen.findByText("Gmail access expires in 5 hours")).toBeVisible();
    expect(screen.getByRole("link", { name: "Reconnect Gmail" })).toHaveAttribute("href", CONNECT);
  });

  it("asks to connect Gmail when it never was", async () => {
    const gmail = { ...connected, connected: false, connected_at: null, expires_at: null };
    server.use(mockApi.get("/api/settings", () => makeAppSettings({ alert_emails: false, gmail })));
    renderWithProviders(<GmailBanner />);

    expect(await screen.findByRole("link", { name: "Connect Gmail" })).toHaveAttribute(
      "href",
      CONNECT,
    );
    expect(screen.getByRole("status")).toHaveTextContent(
      "reads confirmations and security codes, and sends from your account",
    );
  });

  it("says nothing in the demo, even without Gmail", async () => {
    const gmail = { ...connected, connected: false };
    let served = false;
    server.use(
      mockApi.get("/api/settings", () => {
        served = true;
        return makeAppSettings({ demo: true, gmail });
      }),
    );
    renderWithProviders(<GmailBanner />);

    await expect.poll(() => served).toBe(true);
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });
});
