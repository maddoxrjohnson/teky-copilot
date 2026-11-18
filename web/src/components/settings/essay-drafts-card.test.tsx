import { configure, screen, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { Preferences } from "@/lib/api/types";
import { makeAppSettings, makePreferences } from "@/test/fixtures";
import { apiError, mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { EssayDraftsCard } from "./essay-drafts-card";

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

describe("EssayDraftsCard", () => {
  it("is off by default and turns on from fresh preferences", async () => {
    serve();
    const { user } = renderWithProviders(<EssayDraftsCard />);
    const box = await screen.findByRole("checkbox", { name: "Fill essay drafts for me to check" });
    expect(box).not.toBeChecked();
    expect(screen.getByText(/Teky stops on each draft/)).toBeVisible();

    // Saved from another tab after the page loaded: turning this on must keep it.
    const puts = serve({ preferences: makePreferences({ titles: ["Data Analyst"] }) });
    await user.click(box);

    await waitFor(() => expect(puts).toHaveLength(1));
    expect(puts[0]).toMatchObject({ titles: ["Data Analyst"], fill_essay_drafts: true });
    expect(await screen.findByText(/Teky fills in its drafts/)).toBeVisible();
    expect(box).toBeChecked();
  });

  it("turns off again", async () => {
    const puts = serve({ preferences: makePreferences({ fill_essay_drafts: true }) });
    const { user } = renderWithProviders(<EssayDraftsCard />);
    const box = await screen.findByRole("checkbox", { name: "Fill essay drafts for me to check" });
    await waitFor(() => expect(box).toBeChecked());

    await user.click(box);

    await waitFor(() => expect(puts).toHaveLength(1));
    expect(puts[0].fill_essay_drafts).toBe(false);
  });

  it("says why and stays off when the save fails", async () => {
    serve();
    server.use(mockApi.put("/api/preferences", () => apiError(500, "internal_error", "disk full")));
    const { user } = renderWithProviders(<EssayDraftsCard />);
    const box = await screen.findByRole("checkbox", { name: "Fill essay drafts for me to check" });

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
    renderWithProviders(<EssayDraftsCard />);
    expect(
      await screen.findByText(
        "Until search preferences are saved, Teky stops on each essay draft.",
      ),
    ).toBeVisible();
  });

  it("has no control in the demo", async () => {
    serve({ demo: true });
    renderWithProviders(<EssayDraftsCard />);
    expect(await screen.findByText(/Teky stops on each draft/)).toBeVisible();
    await waitFor(() => expect(screen.queryByRole("checkbox")).toBeNull());
  });
});
