import { act, configure, screen, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { Preferences } from "@/lib/api/types";
import { queryKeys } from "@/lib/queries/keys";
import { makeAppSettings, makePreferences } from "@/test/fixtures";
import { apiError, mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { SettingsView } from "./settings-view";

// Edit waits on both the preferences and the settings, which took over the default 1 s under the
// pre-push load.
configure({ asyncUtilTimeout: 3000 });

function field(label: string) {
  return screen.getByText(label, { selector: "dt" }).nextElementSibling as HTMLElement;
}

/** Serves the preferences like the real API: a PUT replaces what the next GET returns. */
function servePreferences(initial: Preferences | null, settings = makeAppSettings()) {
  let current = initial;
  const saved: unknown[] = [];
  server.use(
    mockApi.get("/api/preferences", () =>
      current ? current : apiError(404, "preferences_missing", "preferences.yaml not found"),
    ),
    mockApi.put("/api/preferences", async ({ request }) => {
      const body = (await request.json()) as Preferences;
      saved.push(body);
      current = body;
      return body;
    }),
    mockApi.get("/api/settings", () => settings),
  );
  return saved;
}

describe("editing search preferences", () => {
  it("saves the edits and keeps what the form doesn't show", async () => {
    // Etc/GMT+5 isn't in the browser's zone list, so the form has to add it to keep it.
    const original = makePreferences({
      travel_ok: true,
      timezone: "Etc/GMT+5",
      outreach: {
        work_start_hour: 10,
        work_end_hour: 15,
        follow_up_after_business_days: 3,
        connection_note_chars: 150,
        auto_suggest: false,
      },
      discovery: {
        companies: ["Acme"],
        poll_boards: false,
        alert_emails: true,
        feeds: ["simplify_new_grad"],
        company_lists: [],
      },
      resume_mode: "as_is",
    });
    const saved = servePreferences(original);
    const { user } = renderWithProviders(<SettingsView />);

    await user.click(await screen.findByRole("button", { name: "Edit" }));
    const titles = screen.getByRole("textbox", { name: "Titles" });
    await user.clear(titles);
    // Pasted, not typed: typing this key by key ran past the 5 s timeout under the pre-push load.
    await user.paste("Data Engineer\n Data Engineer \n\nML Engineer, Data Engineer,");
    const percent = screen.getByRole("spinbutton", { name: "Minimum fit (%)" });
    await user.clear(percent);
    await user.type(percent, "75");
    await user.click(screen.getByRole("checkbox", { name: "Read job-alert emails" }));
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(await screen.findByText("Preferences saved")).toBeVisible();
    expect(saved).toEqual([
      {
        ...original,
        titles: ["Data Engineer", "ML Engineer"],
        min_fit_score: 0.75,
        discovery: {
          companies: ["Acme"],
          poll_boards: false,
          alert_emails: false,
          feeds: ["simplify_new_grad"],
          company_lists: [],
        },
      },
    ]);
    expect(await screen.findByRole("button", { name: "Edit" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Save" })).not.toBeInTheDocument();
    expect(field("Minimum fit")).toHaveTextContent("75%");
    expect(screen.getByText("ML Engineer")).toBeInTheDocument();
    // Many steps; the default 5 s ran out under the pre-push load.
  }, 15_000);

  it("shows and saves whether travel is fine", async () => {
    const saved = servePreferences(makePreferences());
    const { user } = renderWithProviders(<SettingsView />);

    await user.click(await screen.findByRole("button", { name: "Edit" }));
    const travel = screen.getByRole("combobox", { name: "Travel for work" });
    expect(travel).toHaveDisplayValue("Not set (ask me each time)");
    await user.selectOptions(travel, "Not wanted");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(saved).toEqual([expect.objectContaining({ travel_ok: false })]));
    expect(await screen.findByRole("button", { name: "Edit" })).toBeInTheDocument();
    expect(field("Travel")).toHaveTextContent("Not wanted");
  });

  it("shows travel that is already fine and lets him unset it", async () => {
    const saved = servePreferences(makePreferences({ travel_ok: true }));
    const { user } = renderWithProviders(<SettingsView />);

    const edit = await screen.findByRole("button", { name: "Edit" });
    expect(field("Travel")).toHaveTextContent("Fine");
    await user.click(edit);
    expect(screen.getByRole("combobox", { name: "Travel for work" })).toHaveDisplayValue("Fine");
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Travel for work" }),
      "Not set (ask me each time)",
    );
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(saved).toEqual([expect.objectContaining({ travel_ok: null })]));
    expect(await screen.findByRole("button", { name: "Edit" })).toBeInTheDocument();
    expect(field("Travel")).toHaveTextContent("Not set");
  });

  it("cancel discards the edits", async () => {
    const saved = servePreferences(makePreferences());
    const { user } = renderWithProviders(<SettingsView />);

    await user.click(await screen.findByRole("button", { name: "Edit" }));
    await user.type(screen.getByRole("textbox", { name: "Keywords" }), "Rust");
    await user.click(screen.getByRole("button", { name: "Cancel" }));

    expect(screen.queryByRole("textbox", { name: "Keywords" })).not.toBeInTheDocument();
    expect(screen.queryByText(/Rust/)).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Edit" }));
    expect(screen.getByRole("textbox", { name: "Keywords" })).toHaveValue(
      "Python\ndistributed systems",
    );
    expect(saved).toEqual([]);
  });

  it("won't send without a title, a sane percent or whole caps", async () => {
    const saved = servePreferences(makePreferences());
    const { user } = renderWithProviders(<SettingsView />);

    await user.click(await screen.findByRole("button", { name: "Edit" }));
    await user.clear(screen.getByRole("textbox", { name: "Titles" }));
    await user.clear(screen.getByRole("spinbutton", { name: "Minimum fit (%)" }));
    await user.type(screen.getByRole("spinbutton", { name: "Minimum fit (%)" }), "150");
    await user.clear(screen.getByRole("spinbutton", { name: "Applications per day" }));
    await user.type(screen.getByRole("spinbutton", { name: "Applications per day" }), "2.5");
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(screen.getByText("Add at least one job title.")).toBeVisible();
    expect(screen.getByText("Use a whole number from 0 to 100.")).toBeVisible();
    expect(screen.getByText("Use a whole number, 0 or more.")).toBeVisible();
    expect(screen.getByRole("textbox", { name: "Titles" })).toHaveAccessibleDescription(
      "Put each entry on its own line; titles can also be split by commas. Add at least one job title.",
    );
    expect(saved).toEqual([]);
  });

  it("shows the server's message and keeps the form as typed", async () => {
    servePreferences(makePreferences());
    server.use(
      mockApi.put("/api/preferences", () =>
        apiError(422, "validation_error", "body.titles: List should have at least 1 item"),
      ),
    );
    const { user } = renderWithProviders(<SettingsView />);

    await user.click(await screen.findByRole("button", { name: "Edit" }));
    const keywords = screen.getByRole("textbox", { name: "Keywords" });
    await user.clear(keywords);
    await user.type(keywords, "Go");
    await user.click(screen.getByRole("button", { name: "Save" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("List should have at least 1 item");
    expect(screen.getByRole("textbox", { name: "Keywords" })).toHaveValue("Go");
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
  });

  it("keeps the minimum fit exactly when it wasn't touched", async () => {
    const saved = servePreferences(makePreferences({ min_fit_score: 0.655 }));
    const { user } = renderWithProviders(<SettingsView />);

    await user.click(await screen.findByRole("button", { name: "Edit" }));
    await user.type(screen.getByRole("textbox", { name: "Keywords" }), "{Enter}Go");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await screen.findByRole("button", { name: "Edit" });
    expect(saved).toHaveLength(1);
    expect((saved[0] as Preferences).min_fit_score).toBe(0.655);
  });

  it("refreshes the settings that come from the preferences", async () => {
    const saved = servePreferences(makePreferences());
    server.use(
      mockApi.get("/api/settings", () =>
        makeAppSettings({
          alert_emails: ((saved.at(-1) ?? makePreferences()) as Preferences).discovery.alert_emails,
        }),
      ),
    );
    const { user } = renderWithProviders(<SettingsView />);

    expect(await screen.findByText("Job-alert emails")).toBeInTheDocument();
    expect(field("Job-alert emails")).toHaveTextContent("On");
    await user.click(await screen.findByRole("button", { name: "Edit" }));
    await user.click(screen.getByRole("checkbox", { name: "Read job-alert emails" }));
    await user.click(screen.getByRole("button", { name: "Save" }));

    await screen.findByRole("button", { name: "Edit" });
    await waitFor(() => expect(field("Job-alert emails")).toHaveTextContent("Off"));
  });

  it("shows the saved values when editing again", async () => {
    servePreferences(makePreferences());
    const { user } = renderWithProviders(<SettingsView />);

    await user.click(await screen.findByRole("button", { name: "Edit" }));
    const keywords = screen.getByRole("textbox", { name: "Keywords" });
    await user.clear(keywords);
    await user.type(keywords, "Rust");
    await user.click(screen.getByRole("button", { name: "Save" }));
    await user.click(await screen.findByRole("button", { name: "Edit" }));

    expect(screen.getByRole("textbox", { name: "Keywords" })).toHaveValue("Rust");
  });

  it("keeps the open form when a background refresh fails", async () => {
    servePreferences(makePreferences());
    const { user, queryClient } = renderWithProviders(<SettingsView />);

    await user.click(await screen.findByRole("button", { name: "Edit" }));
    await user.type(screen.getByRole("textbox", { name: "Keywords" }), "{Enter}Go");
    server.use(
      mockApi.get("/api/preferences", () =>
        apiError(500, "internal_error", "something went wrong"),
      ),
    );
    await act(() => queryClient.refetchQueries({ queryKey: queryKeys.preferences }));

    expect(screen.getByRole("textbox", { name: "Keywords" })).toHaveValue(
      "Python\ndistributed systems\nGo",
    );
    expect(screen.queryByText(/Teky needs at least one job title/)).not.toBeInTheDocument();
  });

  it("links the one-per-line hint to each list", async () => {
    servePreferences(makePreferences());
    const { user } = renderWithProviders(<SettingsView />);

    await user.click(await screen.findByRole("button", { name: "Edit" }));
    expect(screen.getByRole("textbox", { name: "Locations" })).toHaveAccessibleDescription(
      "Put each entry on its own line; titles can also be split by commas.",
    );
  });

  it("offers a form with the defaults when there are no preferences yet", async () => {
    const saved = servePreferences(null);
    const { user } = renderWithProviders(<SettingsView />);

    expect(await screen.findByText(/Teky needs at least one job title/)).toBeVisible();
    expect(screen.getByRole("spinbutton", { name: "Minimum fit (%)" })).toHaveValue(60);
    expect(screen.getByRole("spinbutton", { name: "Applications per day" })).toHaveValue(10);
    expect(screen.getByRole("spinbutton", { name: "Outreach emails per day" })).toHaveValue(5);
    expect(screen.getByRole("checkbox", { name: "Remote jobs are welcome" })).toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Read job-alert emails" })).toBeChecked();
    expect(screen.queryByRole("button", { name: "Cancel" })).not.toBeInTheDocument();

    await user.type(screen.getByRole("textbox", { name: "Titles" }), "Backend Engineer");
    await user.selectOptions(screen.getByRole("combobox", { name: "Time zone" }), "UTC");
    await user.click(screen.getByRole("button", { name: "Save preferences" }));

    // Sonner keeps earlier tests' toasts in its global store.
    expect((await screen.findAllByText("Preferences saved")).length).toBeGreaterThan(0);
    expect(saved).toEqual([
      {
        titles: ["Backend Engineer"],
        keywords: [],
        excluded_keywords: { title: [], anywhere: [] },
        locations: [],
        remote_ok: true,
        part_time_ok: false,
        min_fit_score: 0.6,
        daily_caps: { applications_per_day: 10, outreach_per_day: 5 },
        outreach: {
          work_start_hour: 9,
          work_end_hour: 17,
          follow_up_after_business_days: 5,
          connection_note_chars: 200,
          auto_suggest: true,
        },
        discovery: {
          companies: [],
          poll_boards: true,
          alert_emails: true,
          feeds: [],
          company_lists: [],
        },
        timezone: "UTC",
        resume_mode: "tailored",
        fill_essay_drafts: false,
        travel_ok: null,
        tick_terms_boxes: false,
      },
    ]);
    expect(await screen.findByRole("button", { name: "Edit" })).toBeInTheDocument();
  });

  it("offers no editing in the demo", async () => {
    servePreferences(makePreferences(), makeAppSettings({ demo: true }));
    const { unmount } = renderWithProviders(<SettingsView />);
    expect(await screen.findByText("Backend Engineer")).toBeInTheDocument();
    expect(await screen.findByRole("heading", { name: "Gmail" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Edit" })).not.toBeInTheDocument();
    unmount();

    servePreferences(null, makeAppSettings({ demo: true }));
    renderWithProviders(<SettingsView />);
    expect(await screen.findByText(/There are no preferences in the demo/)).toBeVisible();
    expect(screen.queryByRole("textbox", { name: "Titles" })).not.toBeInTheDocument();
  });
});
