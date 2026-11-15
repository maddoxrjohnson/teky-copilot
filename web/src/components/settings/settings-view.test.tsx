import { screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { Preferences } from "@/lib/api/types";
import { makeAppSettings, makeMasterResume, makePreferences } from "@/test/fixtures";
import { apiError, mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { SettingsView } from "./settings-view";

function field(label: string) {
  return screen.getByText(label, { selector: "dt" }).nextElementSibling as HTMLElement;
}

describe("SettingsView", () => {
  it("shows preferences and settings read-only", async () => {
    server.use(
      mockApi.get("/api/preferences", () => makePreferences({ min_fit_score: 0.65 })),
      mockApi.get("/api/settings", () => makeAppSettings({ llm_configured: false })),
    );
    renderWithProviders(<SettingsView />);

    expect(await screen.findByText("Backend Engineer")).toBeInTheDocument();
    expect(within(field("Excluded in titles")).getByText("staff")).toBeInTheDocument();
    expect(field("Minimum fit")).toHaveTextContent("65%");
    expect(field("Time zone")).toHaveTextContent("America/New_York");

    expect(await screen.findByText(/Dry run: Teky fills the form/)).toBeInTheDocument();
    expect(field("Checks every")).toHaveTextContent("30 minutes");
    expect(field("LLM key")).toHaveTextContent(/Not set/);
    // The extension's pairing label is the one thing to type into.
    expect(screen.getByRole("textbox")).toHaveAccessibleName("Label");
  });

  it("offers a form for missing preferences without hiding the rest", async () => {
    server.use(
      mockApi.get("/api/preferences", () =>
        apiError(404, "preferences_missing", "preferences.yaml not found"),
      ),
      mockApi.get("/api/settings", () => makeAppSettings({ daily_caps: null, outreach: null })),
    );
    renderWithProviders(<SettingsView />);

    expect(await screen.findByRole("textbox", { name: "Titles" })).toBeInTheDocument();
    expect(await screen.findByText("Unknown until preferences.yaml loads")).toBeInTheDocument();
    expect(field("Email cap")).toHaveTextContent("Unknown");
  });

  it("reports an invalid preferences file", async () => {
    server.use(
      mockApi.get("/api/preferences", () =>
        apiError(500, "preferences_invalid", "min_fit_score: must be at most 1"),
      ),
      mockApi.get("/api/settings", () => makeAppSettings()),
    );
    renderWithProviders(<SettingsView />);

    expect(await screen.findByRole("alert")).toHaveTextContent("min_fit_score: must be at most 1");
  });

  it("shows outreach hours and which optional keys are set, never their values", async () => {
    server.use(
      mockApi.get("/api/preferences", () => makePreferences()),
      mockApi.get("/api/settings", () =>
        makeAppSettings({
          brave_configured: true,
          github_configured: false,
          hunter_configured: false,
          gmail_send_blocker: "the Gmail connection wasn't allowed to send mail",
        }),
      ),
    );
    renderWithProviders(<SettingsView />);

    expect(await screen.findByRole("heading", { name: "Outreach" })).toBeInTheDocument();
    expect(field("Sending hours")).toHaveTextContent("Weekdays 09:00–17:00 America/New_York");
    expect(field("Email cap")).toHaveTextContent("5 a day");
    expect(field("Follow-up")).toHaveTextContent("One, after 5 business days with no reply");
    expect(field("Gmail sending")).toHaveTextContent("wasn't allowed to send mail");
    const keys = screen.getByRole("list", { name: "Optional keys" });
    const brave = within(keys).getByText("Brave Search").closest("li")!;
    expect(within(brave).getByText("Set")).toBeInTheDocument();
    const hunter = within(keys).getByText("Hunter").closest("li")!;
    expect(hunter).toHaveTextContent("Not set");
    expect(hunter).toHaveTextContent("guessed addresses stay unverified");
  });

  it("shows when the Gmail connection expires", async () => {
    server.use(
      mockApi.get("/api/preferences", () => makePreferences()),
      mockApi.get("/api/settings", () =>
        makeAppSettings({
          gmail: {
            connected: true,
            connected_at: "2026-10-18T09:00:00Z",
            expires_at: "2026-10-25T09:00:00Z",
            expired: false,
            expires_soon: false,
            connect_url: "http://localhost:8000/api/gmail/connect",
          },
        }),
      ),
    );
    renderWithProviders(<SettingsView />);

    expect(await screen.findByRole("heading", { name: "Gmail" })).toBeInTheDocument();
    expect(field("Connection")).toHaveTextContent("Connected");
    expect(field("Good until")).toHaveTextContent(/Oct 25, 2026/);
    expect(screen.getByRole("link", { name: "Reconnect Gmail" })).toHaveAttribute(
      "href",
      "http://localhost:8000/api/gmail/connect",
    );
  });

  it("flags a lapsed Gmail token and one that never expires", async () => {
    const gmail = { ...makeAppSettings().gmail, expired: true };
    server.use(mockApi.get("/api/settings", () => makeAppSettings({ gmail })));
    const { unmount } = renderWithProviders(<SettingsView />);
    expect(await screen.findByText(/Lapsed/)).toBeInTheDocument();
    unmount();

    const published = { ...makeAppSettings().gmail, expires_at: null };
    server.use(mockApi.get("/api/settings", () => makeAppSettings({ gmail: published })));
    renderWithProviders(<SettingsView />);
    expect(await screen.findByText("Doesn’t expire")).toBeInTheDocument();
  });

  it("says whether job-alert emails are read", async () => {
    server.use(mockApi.get("/api/settings", () => makeAppSettings()));
    const { unmount } = renderWithProviders(<SettingsView />);
    expect(await screen.findByRole("heading", { name: "Gmail" })).toBeInTheDocument();
    expect(field("Job-alert emails")).toHaveTextContent("On");
    unmount();

    server.use(mockApi.get("/api/settings", () => makeAppSettings({ alert_emails: false })));
    renderWithProviders(<SettingsView />);
    expect(await screen.findByRole("heading", { name: "Gmail" })).toBeInTheDocument();
    expect(field("Job-alert emails")).toHaveTextContent("Off");
  });

  it("says which mail Teky searches", async () => {
    server.use(mockApi.get("/api/settings", () => makeAppSettings()));
    const { unmount } = renderWithProviders(<SettingsView />);
    expect(await screen.findByRole("heading", { name: "Gmail" })).toBeInTheDocument();
    expect(field("Mail Teky searches")).toHaveTextContent("Whole inbox, for application mail");
    unmount();

    server.use(
      mockApi.get("/api/settings", () => makeAppSettings({ gmail_ats_senders_only: true })),
    );
    renderWithProviders(<SettingsView />);
    expect(await screen.findByRole("heading", { name: "Gmail" })).toBeInTheDocument();
    expect(field("Mail Teky searches")).toHaveTextContent(
      "Job-application senders and companies you applied to",
    );
  });

  it("leaves the job-alert line out when the preferences can't be read", async () => {
    server.use(mockApi.get("/api/settings", () => makeAppSettings({ alert_emails: null })));
    renderWithProviders(<SettingsView />);
    expect(await screen.findByRole("heading", { name: "Gmail" })).toBeInTheDocument();
    expect(screen.queryByText("Job-alert emails")).not.toBeInTheDocument();
  });

  it("offers to connect Gmail, except in the demo", async () => {
    const never = { connected: false, connected_at: null, expires_at: null };
    const gmail = { ...makeAppSettings().gmail, ...never };
    server.use(mockApi.get("/api/settings", () => makeAppSettings({ gmail })));
    const { unmount } = renderWithProviders(<SettingsView />);
    expect(await screen.findByRole("link", { name: "Connect Gmail" })).toHaveAttribute(
      "href",
      "http://localhost:8000/api/gmail/connect",
    );
    expect(field("Connection")).toHaveTextContent("Not connected");
    unmount();

    server.use(mockApi.get("/api/settings", () => makeAppSettings({ demo: true, gmail })));
    renderWithProviders(<SettingsView />);
    expect(await screen.findByRole("heading", { name: "Gmail" })).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /Connect Gmail/ })).not.toBeInTheDocument();
  });

  it("describes Gmail by what it's used for", async () => {
    server.use(mockApi.get("/api/settings", () => makeAppSettings()));
    const { unmount } = renderWithProviders(<SettingsView />);
    expect(await screen.findByText(/Reads job alerts and sends from your account/)).toBeVisible();
    unmount();

    server.use(mockApi.get("/api/settings", () => makeAppSettings({ alert_emails: false })));
    renderWithProviders(<SettingsView />);
    expect(
      await screen.findByText(
        /Reads confirmations and security codes, and sends from your account/,
      ),
    ).toBeVisible();
    expect(screen.queryByText(/teky auth gmail/)).not.toBeInTheDocument();
  });

  it("says so once Gmail is connected and tidies the address", async () => {
    window.history.replaceState(null, "", "/settings?gmail=connected");
    server.use(mockApi.get("/api/settings", () => makeAppSettings()));
    renderWithProviders(<SettingsView />);

    expect(await screen.findByText("Gmail is connected")).toBeVisible();
    expect(window.location.search).toBe("");
    expect(window.location.pathname).toBe("/settings");
  });

  it("keeps a resume mode switched while the preferences form was open", async () => {
    const puts: Preferences[] = [];
    server.use(
      mockApi.get("/api/preferences", () => makePreferences()),
      mockApi.get("/api/resume/master", () => makeMasterResume()),
      mockApi.put("/api/preferences", async ({ request }) => {
        const body = (await request.json()) as Preferences;
        puts.push(body);
        return body;
      }),
    );
    const { user } = renderWithProviders(<SettingsView />);
    await user.click(await screen.findByRole("button", { name: "Edit" }));
    const toPdf = await screen.findByRole("button", { name: "Switch to your uploaded PDF" });
    await waitFor(() => expect(toPdf).toBeEnabled());
    await user.click(toPdf);
    await waitFor(() => expect(puts).toHaveLength(1));

    await user.click(await screen.findByRole("button", { name: "Save" }));
    await waitFor(() => expect(puts).toHaveLength(2));
    expect(puts[1].resume_mode).toBe("as_is");
  });
});
