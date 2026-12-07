import { configure, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { DEFAULT_PREFERENCES } from "@/components/settings/preferences-form";
import type { Preferences } from "@/lib/api/types";
import { queryKeys } from "@/lib/queries/keys";
import { makePreferences } from "@/test/fixtures";
import { apiError, mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { PreferencesStep } from "./preferences-step";

configure({ asyncUtilTimeout: 3000 });

function serve(initial: Preferences | null) {
  const puts: Preferences[] = [];
  server.use(
    mockApi.get("/api/preferences", () =>
      initial ? initial : apiError(404, "preferences_missing", "preferences.yaml not found"),
    ),
    mockApi.put("/api/preferences", async ({ request }) => {
      const body = (await request.json()) as Preferences;
      puts.push(body);
      return body;
    }),
  );
  return puts;
}

function renderStep() {
  const props = { onNext: vi.fn(), onBack: vi.fn() };
  return { ...renderWithProviders(<PreferencesStep {...props} />), props };
}

describe("what he's looking for", () => {
  it("creates the preferences from the defaults, sending the PDF as is", async () => {
    const puts = serve(null);
    const { user, props, queryClient } = renderStep();
    const invalidate = vi.spyOn(queryClient, "invalidateQueries");

    const titles = await screen.findByRole("textbox", { name: "Job titles" });
    expect(titles).toHaveValue("");
    await user.click(titles);
    await user.paste("Business Analyst\n\nIT Business Analyst");
    await user.click(screen.getByRole("textbox", { name: "Locations" }));
    await user.paste("Chicago, IL");
    await user.click(screen.getByRole("checkbox", { name: "Open to remote jobs" }));
    await user.click(screen.getByRole("button", { name: "Next" }));

    await vi.waitFor(() => expect(props.onNext).toHaveBeenCalled());
    expect(puts).toEqual([
      {
        ...DEFAULT_PREFERENCES,
        titles: ["Business Analyst", "IT Business Analyst"],
        locations: ["Chicago, IL"],
        remote_ok: false,
        resume_mode: "as_is",
        discovery: { ...DEFAULT_PREFERENCES.discovery, alert_emails: false },
        timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
      },
    ]);
    expect(invalidate).toHaveBeenCalledWith({ queryKey: queryKeys.onboarding });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: queryKeys.settings });
    expect(queryClient.getQueryData(queryKeys.preferences)).toEqual(puts[0]);
  });

  it("reads titles typed on one line with commas as separate titles", async () => {
    const puts = serve(null);
    const { user, props } = renderStep();

    await user.click(await screen.findByRole("textbox", { name: "Job titles" }));
    await user.paste("Business Analyst, IT Analyst,Analyst, Consultant,\nIT Analyst");
    await user.click(screen.getByRole("textbox", { name: "Locations" }));
    await user.paste("New York, NY");
    await user.click(screen.getByRole("button", { name: "Next" }));

    await vi.waitFor(() => expect(props.onNext).toHaveBeenCalled());
    expect(puts[0]?.titles).toEqual(["Business Analyst", "IT Analyst", "Analyst", "Consultant"]);
    expect(puts[0]?.locations).toEqual(["New York, NY"]);
  });

  it("keeps what it doesn't show when editing saved preferences", async () => {
    const original = makePreferences({
      timezone: "America/Denver",
      discovery: {
        companies: ["Acme"],
        poll_boards: false,
        alert_emails: true,
        feeds: ["simplify_new_grad"],
        company_lists: [],
      },
    });
    const puts = serve(original);
    const { user, props } = renderStep();

    const titles = await screen.findByRole("textbox", { name: "Job titles" });
    expect(titles).toHaveValue("Backend Engineer\nPlatform Engineer");
    await user.clear(titles);
    await user.paste("Data Analyst");
    await user.click(screen.getByRole("button", { name: "Next" }));

    await vi.waitFor(() => expect(props.onNext).toHaveBeenCalled());
    expect(puts).toEqual([
      {
        ...original,
        titles: ["Data Analyst"],
        discovery: {
          companies: ["Acme"],
          poll_boards: false,
          alert_emails: true,
          feeds: ["simplify_new_grad"],
          company_lists: [],
        },
      },
    ]);
  });

  it("keeps alert emails, resume mode and exclusions a saved search already has", async () => {
    const original = makePreferences();
    const puts = serve(original);
    const { user, props } = renderStep();

    const titles = await screen.findByRole("textbox", { name: "Job titles" });
    await user.clear(titles);
    await user.paste("Data Analyst");
    await user.click(screen.getByRole("button", { name: "Next" }));

    await vi.waitFor(() => expect(props.onNext).toHaveBeenCalled());
    expect(puts).toEqual([{ ...original, titles: ["Data Analyst"] }]);
  });

  it("needs at least one title and never shows the alert-email switch", async () => {
    const puts = serve(null);
    const { user, props } = renderStep();

    await user.click(await screen.findByRole("button", { name: "Next" }));

    expect(screen.getByText("Add at least one job title.")).toBeVisible();
    expect(screen.queryByRole("checkbox", { name: /alert/i })).not.toBeInTheDocument();
    expect(puts).toEqual([]);
    expect(props.onNext).not.toHaveBeenCalled();
  });

  it("starts from the defaults over a saved search it can't read", async () => {
    const puts = serve(null);
    server.use(
      mockApi.get("/api/preferences", () =>
        apiError(500, "preferences_invalid", "preferences.yaml is invalid"),
      ),
    );
    const { user, props } = renderStep();

    expect(await screen.findByRole("note")).toHaveTextContent(
      "Saving replaces your saved search settings with these.",
    );
    await user.click(screen.getByRole("textbox", { name: "Job titles" }));
    await user.paste("Business Analyst");
    await user.click(screen.getByRole("button", { name: "Next" }));

    await vi.waitFor(() => expect(props.onNext).toHaveBeenCalled());
    expect(puts[0]).toMatchObject({
      outreach: DEFAULT_PREFERENCES.outreach,
      titles: ["Business Analyst"],
      resume_mode: "as_is",
    });
  });

  it("keeps the form and what he typed when a later refetch fails", async () => {
    serve(makePreferences());
    const { user, queryClient } = renderStep();

    const titles = await screen.findByRole("textbox", { name: "Job titles" });
    await user.clear(titles);
    await user.paste("Data Analyst");
    server.use(mockApi.get("/api/preferences", () => apiError(500, "internal_error", "boom")));
    await queryClient.refetchQueries({ queryKey: queryKeys.preferences });
    await waitFor(() =>
      expect(queryClient.getQueryState(queryKeys.preferences)?.error).not.toBeNull(),
    );

    expect(screen.queryByText("Couldn’t load your search.")).not.toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "Job titles" })).toHaveValue("Data Analyst");
  });
});
