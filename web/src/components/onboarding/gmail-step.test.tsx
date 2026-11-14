import { configure, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { AppSettings } from "@/lib/api/types";
import { makeAppSettings } from "@/test/fixtures";
import { mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { GmailStep } from "./gmail-step";

configure({ asyncUtilTimeout: 3000 });

const DISCONNECTED = {
  ...makeAppSettings().gmail,
  connected: false,
  connected_at: null,
  expires_at: null,
};

function renderStep(settings: AppSettings) {
  server.use(mockApi.get("/api/settings", () => settings));
  const props = { onNext: vi.fn(), onBack: vi.fn() };
  return { ...renderWithProviders(<GmailStep {...props} />), props };
}

describe("connecting Gmail", () => {
  it("links to Google and comes back to the wizard", async () => {
    renderStep(makeAppSettings({ gmail: DISCONNECTED }));
    const link = await screen.findByRole("link", { name: "Connect Gmail" });
    expect(link).toHaveAttribute("href", "http://localhost:8000/api/gmail/connect?then=onboarding");
    expect(screen.queryByText("Connected")).not.toBeInTheDocument();
  });

  it("is honest about what Google's screen says and what Teky searches", async () => {
    renderStep(makeAppSettings({ gmail: DISCONNECTED, gmail_ats_senders_only: false }));
    expect(await screen.findByText(/can read all your mail/)).toBeVisible();
    expect(screen.getByText(/searches your inbox for mail about your applications/)).toBeVisible();
    expect(screen.getByText(/job alerts, confirmations and security codes/)).toBeVisible();
    // Nothing to lapse until he connects.
    expect(screen.queryByText(/expires|reconnect/)).not.toBeInTheDocument();
  });

  it("says when access runs out, from Google's expiry", async () => {
    const expires_at = new Date(Date.now() + 3 * 86_400_000 + 60_000).toISOString();
    renderStep(makeAppSettings({ gmail: { ...makeAppSettings().gmail, expires_at } }));
    expect(await screen.findByText(/Gmail access expires in 3 days/)).toBeVisible();
    expect(screen.getByText(/a banner at the top asks you to reconnect/)).toBeVisible();
  });

  it("says nothing about running out when access doesn't expire", async () => {
    renderStep(makeAppSettings({ gmail: { ...makeAppSettings().gmail, expires_at: null } }));
    expect(await screen.findByText("Connected")).toBeVisible();
    expect(screen.queryByText(/expires/)).not.toBeInTheDocument();
  });

  it("says when Teky only searches mail from application systems", async () => {
    renderStep(makeAppSettings({ gmail: DISCONNECTED, gmail_ats_senders_only: true }));
    expect(
      await screen.findByText(/only searches mail from job application systems/),
    ).toBeVisible();
    expect(screen.queryByText(/searches your inbox/)).not.toBeInTheDocument();
  });

  it("can be skipped, or left to go back", async () => {
    const { user, props } = renderStep(makeAppSettings({ gmail: DISCONNECTED }));
    await user.click(await screen.findByRole("button", { name: "Skip for now" }));
    expect(props.onNext).toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Back" }));
    expect(props.onBack).toHaveBeenCalled();
  });

  it("asks to reconnect once access has lapsed", async () => {
    renderStep(makeAppSettings({ gmail: { ...makeAppSettings().gmail, expired: true } }));
    expect(await screen.findByRole("link", { name: "Reconnect Gmail" })).toHaveAttribute(
      "href",
      "http://localhost:8000/api/gmail/connect?then=onboarding",
    );
    expect(screen.getByRole("button", { name: "Skip for now" })).toBeVisible();
  });

  it("says it's connected and moves on with Next", async () => {
    const { user, props } = renderStep(makeAppSettings());
    expect(await screen.findByText("Connected")).toBeVisible();
    expect(screen.queryByRole("link", { name: /Connect Gmail/ })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Next" }));
    expect(props.onNext).toHaveBeenCalled();
  });

  it("offers no connection in the demo", async () => {
    renderStep(makeAppSettings({ demo: true, gmail: DISCONNECTED }));
    expect(await screen.findByText(/The demo doesn’t connect to Gmail/)).toBeVisible();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });
});
