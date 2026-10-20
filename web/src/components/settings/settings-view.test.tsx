import { screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { makeAppSettings, makePreferences } from "@/test/fixtures";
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

    const linkedin = (await screen.findByText("LinkedIn outreach")).closest("li")!;
    expect(within(linkedin).getByText("low_confidence")).toBeInTheDocument();
    expect(field("Checks every")).toHaveTextContent("30 minutes");
    expect(field("LLM key")).toHaveTextContent(/Not set/);
    // The extension's pairing label is the one thing to type into.
    expect(screen.getByRole("textbox")).toHaveAccessibleName("Label");
  });

  it("explains a missing preferences.yaml without hiding the rest", async () => {
    server.use(
      mockApi.get("/api/preferences", () =>
        apiError(404, "preferences_missing", "preferences.yaml not found"),
      ),
      mockApi.get("/api/settings", () => makeAppSettings({ daily_caps: null })),
    );
    renderWithProviders(<SettingsView />);

    expect(await screen.findByText(/There is no/)).toHaveTextContent("preferences.yaml");
    expect(await screen.findByText("Unknown until preferences.yaml loads")).toBeInTheDocument();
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
});
