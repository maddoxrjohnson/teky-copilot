import { configure, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { MasterResume } from "@/lib/api/types";
import { makeMasterResume, makeResumeImport } from "@/test/fixtures";
import { queryKeys } from "@/lib/queries/keys";
import { apiError, mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { ReviewStep } from "./review-step";

configure({ asyncUtilTimeout: 3000 });

const UPLOADED_AT = "2026-11-13T09:00:00.123456Z";

const draft = makeMasterResume({
  contact: {
    name: "Morgan Elis",
    email: "morgan.ellis@example.com",
    phone: null,
    location: null,
    links: [],
  },
  education: [
    {
      school: "State College",
      degree: "BS Business",
      location: null,
      start: null,
      end: "May 2015",
      gpa: null,
      coursework: [],
    },
  ],
});

// The upload each save said it reviewed.
let reviewed: (string | null)[] = [];

function serve({
  imported = makeResumeImport({
    status: "ready",
    master: draft,
    warnings: ["Check the dates."],
    uploaded_at: UPLOADED_AT,
  }),
  saved = null as MasterResume | null,
} = {}) {
  const puts: MasterResume[] = [];
  reviewed = [];
  server.use(
    mockApi.get("/api/resume/import", () => imported),
    mockApi.get("/api/resume/master", () =>
      saved ? saved : apiError(404, "not_found", "no master resume; see resume/example.yaml"),
    ),
    mockApi.put("/api/resume/master", async ({ request }) => {
      const body = (await request.json()) as MasterResume;
      puts.push(body);
      reviewed.push(new URL(request.url).searchParams.get("reviewed_upload"));
      return body;
    }),
  );
  return puts;
}

function renderStep(preferDraft = false) {
  const props = { onNext: vi.fn(), onBack: vi.fn() };
  return { ...renderWithProviders(<ReviewStep preferDraft={preferDraft} {...props} />), props };
}

describe("checking what Teky read", () => {
  it("saves the corrected draft and keeps everything else", async () => {
    const puts = serve();
    const { user, props } = renderStep();

    expect(await screen.findByText("Check the dates.")).toBeVisible();
    expect(screen.getByText("Cut p99 latency by 40%")).toBeVisible();

    // Pasted, not typed: key by key this ran past 5 s under the pre-push load.
    await user.clear(screen.getByRole("textbox", { name: "Name" }));
    await user.paste("Morgan Ellis");
    const job = within(screen.getByRole("group", { name: "Job 1" }));
    await user.clear(job.getByRole("textbox", { name: "Role" }));
    await user.paste("Business Analyst");
    const school = within(screen.getByRole("group", { name: "School 1" }));
    await user.clear(school.getByRole("textbox", { name: "End" }));
    await user.paste("Dec 2015");
    await user.click(screen.getByRole("button", { name: "Next" }));

    await vi.waitFor(() => expect(props.onNext).toHaveBeenCalled());
    expect(puts).toEqual([
      {
        ...draft,
        contact: { ...draft.contact, name: "Morgan Ellis" },
        experience: [{ ...draft.experience[0], role: "Business Analyst" }],
        education: [{ ...draft.education[0], end: "Dec 2015" }],
      },
    ]);
  }, 15_000);

  it("won't save with a required box empty", async () => {
    const puts = serve();
    const { user, props } = renderStep();

    const job = within(await screen.findByRole("group", { name: "Job 1" }));
    await user.clear(job.getByRole("textbox", { name: "Organization" }));
    await user.click(screen.getByRole("button", { name: "Next" }));

    // Validation renders after the click settles, which can lag under load.
    await waitFor(() =>
      expect(job.getByRole("textbox", { name: "Organization" })).toHaveAccessibleDescription(
        "Fill this in.",
      ),
    );
    expect(puts).toEqual([]);
    expect(props.onNext).not.toHaveBeenCalled();
  });

  it("reviews the saved resume when there is no new draft", async () => {
    const saved = makeMasterResume({
      contact: {
        name: "Morgan Ellis",
        email: "m@example.com",
        phone: null,
        location: null,
        links: [],
      },
    });
    serve({ imported: makeResumeImport(), saved });
    renderStep();

    expect(await screen.findByRole("textbox", { name: "Name" })).toHaveValue("Morgan Ellis");
    expect(screen.queryByText("Check the dates.")).not.toBeInTheDocument();
  });

  it("says which upload it reviewed when saving the draft", async () => {
    serve();
    const { user, props } = renderStep();

    await user.click(await screen.findByRole("button", { name: "Next" }));

    await vi.waitFor(() => expect(props.onNext).toHaveBeenCalled());
    expect(reviewed).toEqual([UPLOADED_AT]);
  });

  it("names no upload when saving the saved resume", async () => {
    serve({
      imported: makeResumeImport({ status: "ready", master: draft, confirmed: true }),
      saved: makeMasterResume(),
    });
    const { user, props } = renderStep();

    expect(await screen.findByRole("textbox", { name: "Name" })).toHaveValue(
      makeMasterResume().contact.name,
    );
    await user.click(screen.getByRole("button", { name: "Next" }));

    await vi.waitFor(() => expect(props.onNext).toHaveBeenCalled());
    expect(reviewed).toEqual([null]);
  });

  it("prefers a fresh upload over an older saved resume", async () => {
    serve({ saved: makeMasterResume({ contact: { ...draft.contact, name: "Old Name" } }) });
    renderStep(true);

    expect(await screen.findByRole("textbox", { name: "Name" })).toHaveValue("Morgan Elis");
  });

  it("shows the demo's refusal and stays put", async () => {
    serve();
    server.use(
      mockApi.put("/api/resume/master", () =>
        apiError(409, "conflict", "the demo can't save changes"),
      ),
    );
    const { user, props } = renderStep();

    await user.click(await screen.findByRole("button", { name: "Next" }));

    expect(await screen.findByText("the demo can't save changes")).toBeVisible();
    expect(props.onNext).not.toHaveBeenCalled();
  });

  it("won't review an older draft when the saved resume fails to load", async () => {
    const puts = serve();
    server.use(mockApi.get("/api/resume/master", () => apiError(500, "internal_error", "boom")));
    const { user } = renderStep();

    expect(await screen.findByText("Couldn’t load your saved resume.")).toBeVisible();
    expect(screen.queryByRole("textbox", { name: "Name" })).toBeNull();

    serve({ saved: makeMasterResume({ contact: { ...draft.contact, name: "Morgan Ellis" } }) });
    await user.click(screen.getByRole("button", { name: /try again/i }));
    expect(await screen.findByRole("textbox", { name: "Name" })).toHaveValue("Morgan Ellis");
    expect(puts).toEqual([]);
  });

  it("keeps the saved resume and his edits when a later refetch fails", async () => {
    const saved = makeMasterResume({ contact: { ...draft.contact, name: "Morgan Ellis" } });
    serve({ saved });
    const { user, queryClient } = renderStep();

    const location = await screen.findByRole("textbox", { name: "Location" });
    expect(screen.getByRole("textbox", { name: "Name" })).toHaveValue("Morgan Ellis");
    await user.type(location, "Springfield, IL");
    server.use(mockApi.get("/api/resume/master", () => apiError(500, "internal_error", "boom")));
    await queryClient.refetchQueries({ queryKey: queryKeys.resume.master });
    await waitFor(() =>
      expect(queryClient.getQueryState(queryKeys.resume.master)?.error).not.toBeNull(),
    );

    expect(screen.getByRole("textbox", { name: "Name" })).toHaveValue("Morgan Ellis");
    expect(screen.getByRole("textbox", { name: "Location" })).toHaveValue("Springfield, IL");
  });
});
