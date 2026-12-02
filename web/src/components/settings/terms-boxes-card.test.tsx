import { configure, screen, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { Preferences } from "@/lib/api/types";
import { makeAppSettings, makePreferences } from "@/test/fixtures";
import { apiError, mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { TermsBoxesCard } from "./terms-boxes-card";

configure({ asyncUtilTimeout: 5000 });

function serve({
  preferences = makePreferences(),
  demo = false,
}: { preferences?: Preferences; demo?: boolean } = {}) {
  const puts: Preferences[] = [];
  server.use(
    mockApi.get("/api/preferences", () => preferences),
    mockApi.get("/api/settings", () => makeAppSettings({ demo })),
    mockApi.put("/api/preferences", async ({ request }) => {
      const body = (await request.json()) as Preferences;
      puts.push(body);
      return body;
    }),
  );
  return puts;
}

describe("TermsBoxesCard", () => {
  it("is off by default and turns on from fresh preferences", async () => {
    serve();
    const { user } = renderWithProviders(<TermsBoxesCard />);
    const box = await screen.findByRole("checkbox", {
      name: "Tick plain terms and privacy-policy boxes, and agree that my application is true",
    });
    expect(box).not.toBeChecked();
    expect(screen.getByText(/Teky stops on each terms box/)).toBeVisible();

    // Saved from another tab after the page loaded: turning this on must keep it.
    const puts = serve({ preferences: makePreferences({ titles: ["Data Analyst"] }) });
    await user.click(box);

    await waitFor(() => expect(puts).toHaveLength(1));
    expect(puts[0]).toMatchObject({ titles: ["Data Analyst"], tick_terms_boxes: true });
    expect(await screen.findByText(/Teky ticks these plain boxes/)).toBeVisible();
    expect(box).toBeChecked();
  });

  it("turns off again", async () => {
    const puts = serve({ preferences: makePreferences({ tick_terms_boxes: true }) });
    const { user } = renderWithProviders(<TermsBoxesCard />);
    const box = await screen.findByRole("checkbox", {
      name: "Tick plain terms and privacy-policy boxes, and agree that my application is true",
    });
    await waitFor(() => expect(box).toBeChecked());

    await user.click(box);

    await waitFor(() => expect(puts).toHaveLength(1));
    expect(puts[0].tick_terms_boxes).toBe(false);
  });

  it("says why and stays off when the save fails", async () => {
    serve();
    server.use(mockApi.put("/api/preferences", () => apiError(500, "internal_error", "disk full")));
    const { user } = renderWithProviders(<TermsBoxesCard />);
    const box = await screen.findByRole("checkbox", {
      name: "Tick plain terms and privacy-policy boxes, and agree that my application is true",
    });

    await user.click(box);

    expect(await screen.findByRole("alert")).toHaveTextContent("disk full");
    expect(box).not.toBeChecked();
  });

  it("explains the default before any preferences are saved", async () => {
    serve();
    server.use(
      mockApi.get("/api/preferences", () =>
        apiError(404, "preferences_missing", "no preferences yet"),
      ),
    );
    renderWithProviders(<TermsBoxesCard />);
    expect(
      await screen.findByText("Until search preferences are saved, Teky stops on each terms box."),
    ).toBeVisible();
  });

  it("has no control in the demo", async () => {
    serve({ demo: true });
    renderWithProviders(<TermsBoxesCard />);
    expect(await screen.findByText(/Teky stops on each terms box/)).toBeVisible();
    await waitFor(() => expect(screen.queryByRole("checkbox")).toBeNull());
  });
});
