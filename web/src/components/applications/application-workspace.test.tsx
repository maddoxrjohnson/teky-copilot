import { act, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { Application } from "@/lib/api/types";
import {
  makeAppSettings,
  makeApplication,
  makeContact,
  makeEvent,
  makeFormAnswer,
  makeJobDetail,
  makeMasterResume,
  makePreparedForm,
  makeResumeVersion,
  makeReviewItem,
  makeTailoredSnapshot,
  page,
} from "@/test/fixtures";
import { apiError, mockApi } from "@/test/msw";
import { memoryRouter } from "@/test/navigation";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { ApplicationWorkspace } from "./application-workspace";

vi.mock("next/navigation", () => import("@/test/navigation").then((m) => m.nextNavigationMock));

function seed(overrides: Partial<Application> = {}, { tailored = true } = {}) {
  const job = makeJobDetail({
    title: "Backend Engineer",
    apply_url: "https://acme.example/jobs/42",
  });
  const version = makeResumeVersion({
    job_id: job.id,
    source_fact_ids: ["acme-latency", "acme-oncall"],
    tailored: tailored ? makeTailoredSnapshot() : null,
  });
  const application = makeApplication({
    job_id: job.id,
    job: {
      id: job.id,
      title: job.title,
      company_id: job.company.id,
      company_name: job.company.name,
      location: job.location,
      apply_url: job.apply_url,
      fit_score: job.fit_score,
    },
    resume_version_id: version.id,
    ...overrides,
  });
  const item = makeReviewItem({ subject_id: application.id });
  const reviewQueries: URLSearchParams[] = [];
  const events = [
    makeEvent({ entity_id: application.id, kind: "created", created_at: "2026-10-18T09:00:00Z" }),
    makeEvent({
      entity_id: application.id,
      kind: "resume_tailored",
      payload: { resume_version_id: version.id, verified: true, rewritten: ["acme-latency"] },
    }),
    makeEvent({
      entity_id: application.id,
      kind: "status_changed",
      payload: { from: "tailored", to: "pending_review", reason: null, actor: "system" },
    }),
  ];

  server.use(
    mockApi.get("/api/applications/{application_id}", () => application),
    mockApi.get("/api/jobs/{job_id}", () => job),
    mockApi.get("/api/events", ({ request }) =>
      new URL(request.url).searchParams.get("entity_id") === application.id
        ? page(events)
        : page([]),
    ),
    mockApi.get("/api/resume-versions/{version_id}", () => version),
    mockApi.get("/api/resume/master", () => makeMasterResume()),
    mockApi.get("/api/review-items", ({ request }) => {
      const query = new URL(request.url).searchParams;
      reviewQueries.push(query);
      return query.get("status") === "pending" && query.get("subject_id") === application.id
        ? page([item])
        : page([]);
    }),
  );
  return { application, item, job, reviewQueries };
}

describe("ApplicationWorkspace", () => {
  it("goes back to the list it was opened from, filters and page kept", async () => {
    const { application } = seed();
    memoryRouter.reset(
      `/applications/${application.id}?from=${encodeURIComponent("status=pending_review&page=2")}`,
    );
    renderWithProviders(<ApplicationWorkspace id={application.id} />);

    expect(screen.getByRole("link", { name: "Applications" })).toHaveAttribute(
      "href",
      "/applications?status=pending_review&page=2",
    );
  });

  it("goes back to the whole list when opened from anywhere else", async () => {
    const { application } = seed();
    memoryRouter.reset(`/applications/${application.id}`);
    renderWithProviders(<ApplicationWorkspace id={application.id} />);

    expect(screen.getByRole("link", { name: "Applications" })).toHaveAttribute(
      "href",
      "/applications",
    );
  });

  it("keeps a from that names another site inside the list's query", async () => {
    const { application } = seed();
    memoryRouter.reset(
      `/applications/${application.id}?from=${encodeURIComponent("//evil.example/x?status=a")}`,
    );
    renderWithProviders(<ApplicationWorkspace id={application.id} />);

    const href = screen.getByRole("link", { name: "Applications" }).getAttribute("href")!;
    expect(new URL(href, "http://localhost").origin).toBe("http://localhost");
    expect(href.startsWith("/applications?")).toBe(true);
  });

  it("lays out the job, resume changes and timeline", async () => {
    const { application, reviewQueries } = seed();
    const { user } = renderWithProviders(<ApplicationWorkspace id={application.id} />);

    expect(
      await screen.findByRole("heading", { level: 1, name: "Backend Engineer" }),
    ).toBeVisible();
    expect(await screen.findByRole("link", { name: /View posting/ })).toHaveAttribute(
      "href",
      "https://acme.example/jobs/42",
    );

    expect(screen.getByRole("link", { name: /^Resume ?\(opens the PDF/ })).toHaveAttribute(
      "href",
      expect.stringContaining(`/api/resume-versions/${application.resume_version_id}/pdf`),
    );

    await user.click(await screen.findByRole("tab", { name: "Changes" }));
    const latency = (await screen.findByText("Cut p99 latency by 40%")).closest("li")!;
    expect(within(latency).getByText("Rewritten")).toBeInTheDocument();
    expect(latency).toHaveTextContent("Cut p99 API latency by 40% with Redis caching");
    const oncall = screen.getByText("Ran the on-call rotation").closest("li")!;
    expect(within(oncall).getByText("Fallback")).toBeInTheDocument();
    expect(Object.fromEntries(reviewQueries[0])).toEqual({
      status: "pending",
      subject_id: application.id,
    });

    expect(screen.getByText("Application created")).toBeInTheDocument();
    expect(screen.getByText("tailored → pending review")).toBeInTheDocument();
  });

  it("records the company's response on a submitted application", async () => {
    const { application } = seed({ status: "submitted", submitted_at: "2026-10-19T12:00:00Z" });
    const sent: unknown[] = [];
    let current = application;
    server.use(
      mockApi.get("/api/applications/{application_id}", () => current),
      mockApi.patch("/api/applications/{application_id}/outcome", async ({ request }) => {
        const body = (await request.json()) as { outcome: Application["outcome"] };
        sent.push(body);
        current = { ...application, outcome: body.outcome, outcome_at: "2026-10-20T12:00:00Z" };
        return current;
      }),
    );
    const { user } = renderWithProviders(<ApplicationWorkspace id={application.id} />);

    const select = await screen.findByRole("combobox", { name: "Outcome" });
    expect(select).toHaveTextContent("No response yet");
    await user.click(select);
    await user.click(screen.getByRole("option", { name: "Interview" }));

    await waitFor(() => expect(select).toHaveTextContent("Interview"));
    expect(sent).toEqual([{ outcome: "interview" }]);
    expect(await screen.findByText(/Recorded/)).toBeInTheDocument();
  });

  it("records a stage of interviewing by hand", async () => {
    const { application } = seed({ status: "submitted", submitted_at: "2026-10-19T12:00:00Z" });
    const sent: unknown[] = [];
    server.use(
      mockApi.post("/api/applications/{application_id}/interviews", async ({ request }) => {
        sent.push(await request.json());
        return { ...application, outcome: "interview" as const };
      }),
    );
    const { user } = renderWithProviders(<ApplicationWorkspace id={application.id} />);

    await user.click(await screen.findByRole("combobox", { name: "Add interview stage" }));
    await user.click(screen.getByRole("option", { name: "Online assessment" }));

    await waitFor(() => expect(sent).toEqual([{ kind: "online_assessment" }]));
    expect(await screen.findByText("Interview stage recorded")).toBeInTheDocument();
  });

  it("shows an application the user sent themselves, with no resume or form", async () => {
    const { application } = seed({
      status: "submitted",
      channel: "outside",
      resume_version_id: null,
      submitted_at: "2026-10-01T15:30:00Z",
      applied_at: "2026-10-01T15:30:00Z",
    });
    server.use(
      mockApi.get("/api/events", () =>
        page([
          makeEvent({
            entity_id: application.id,
            kind: "recorded_from_email",
            payload: { subject: "Thank you for applying to Acme", gmail_id: "g1" },
          }),
        ]),
      ),
    );
    renderWithProviders(<ApplicationWorkspace id={application.id} />);

    expect(await screen.findByRole("note")).toHaveTextContent(
      "You applied to this one yourself. Teky recorded it from the confirmation email of Oct 1, 2026",
    );
    expect(screen.getByText("Applied yourself")).toBeInTheDocument();
    expect(await screen.findByRole("combobox", { name: "Outcome" })).toBeInTheDocument();
    expect(await screen.findByText("Recorded from a confirmation email")).toBeInTheDocument();
    expect(screen.getByText("Thank you for applying to Acme")).toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: "Form" })).not.toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: "Resume" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Approve/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Re-tailor/ })).not.toBeInTheDocument();
  });

  it("has no outcome before the application is submitted", async () => {
    const { application } = seed();
    renderWithProviders(<ApplicationWorkspace id={application.id} />);
    await screen.findByRole("heading", { level: 1, name: "Backend Engineer" });
    expect(screen.queryByRole("combobox", { name: "Outcome" })).not.toBeInTheDocument();
  });

  it("lists people at the job's company", async () => {
    const { application, job } = seed();
    server.use(
      mockApi.get("/api/companies/{company_id}/contacts", ({ params }) =>
        params.company_id === job.company.id ? [makeContact({ full_name: "Priya Raman" })] : [],
      ),
    );
    renderWithProviders(<ApplicationWorkspace id={application.id} />);

    expect(await screen.findByRole("heading", { name: "People" })).toBeInTheDocument();
    expect(await screen.findByRole("listitem", { name: "Priya Raman" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Find people" })).toBeEnabled();
  });

  it("shows no people when outreach is off", async () => {
    const { application } = seed();
    server.use(mockApi.get("/api/settings", () => makeAppSettings({ outreach_enabled: false })));
    renderWithProviders(<ApplicationWorkspace id={application.id} />);

    await screen.findByRole("heading", { level: 1, name: "Backend Engineer" });
    await waitFor(() =>
      expect(screen.queryByRole("heading", { name: "People" })).not.toBeInTheDocument(),
    );
  });

  it("approves only after confirming", async () => {
    const { application, item } = seed();
    let approvedId: string | undefined;
    server.use(
      mockApi.post("/api/review-items/{item_id}/approve", ({ params }) => {
        approvedId = String(params.item_id);
        return makeReviewItem({ ...item, status: "approved" });
      }),
    );
    const { user } = renderWithProviders(<ApplicationWorkspace id={application.id} />);

    await user.click(await screen.findByRole("button", { name: "Approve" }));
    const dialog = await screen.findByRole("dialog", { name: "Approve this application?" });
    expect(approvedId).toBeUndefined();

    await user.click(within(dialog).getByRole("button", { name: "Approve" }));
    await waitFor(() => expect(approvedId).toBe(item.id));
    expect(await screen.findByText("Application approved")).toBeInTheDocument();
    expect(screen.queryByText(/Nothing waiting on you/)).not.toBeInTheDocument();
    // The Approve button is gone from the tab order now; focus stays in the actions group.
    expect(document.activeElement).not.toBe(document.body);
  });

  it("lets one approval submit for real while dry run is on", async () => {
    const { application, item } = seed();
    let body: unknown;
    server.use(
      mockApi.get("/api/settings", () => makeAppSettings({ apply_dry_run: true })),
      mockApi.post("/api/review-items/{item_id}/approve", async ({ request }) => {
        body = await request.json();
        return makeReviewItem({ ...item, status: "approved" });
      }),
    );
    const { user } = renderWithProviders(<ApplicationWorkspace id={application.id} />);

    await user.click(await screen.findByRole("button", { name: "Approve" }));
    const dialog = await screen.findByRole("dialog", { name: "Approve this application?" });
    expect(dialog).toHaveTextContent("stops before submitting (dry run)");
    await user.click(within(dialog).getByRole("checkbox", { name: /Submit this one for real/ }));
    expect(dialog).toHaveTextContent("clears Backend Engineer");
    await user.click(within(dialog).getByRole("button", { name: "Approve and submit" }));

    await waitFor(() =>
      expect(body).toEqual({ notes: null, acknowledge_warnings: false, submit_for_real: true }),
    );
  });

  it("says an original resume goes out as it is when approving", async () => {
    const { application } = seed();
    server.use(
      mockApi.get("/api/resume-versions/{version_id}", () =>
        makeResumeVersion({ id: application.resume_version_id!, original: true }),
      ),
    );
    const { user } = renderWithProviders(<ApplicationWorkspace id={application.id} />);

    expect(await screen.findByText("Your resume, unchanged")).toBeInTheDocument();
    await user.click(await screen.findByRole("button", { name: "Approve" }));
    const dialog = await screen.findByRole("dialog", { name: "Approve this application?" });
    expect(dialog).toHaveTextContent("with your own resume and answers shown here");
    expect(dialog).not.toHaveTextContent("tailored");
  });

  it("offers no approval on a practice run until it's made real", async () => {
    const { application } = seed({ practice: true });
    let current = application;
    let madeReal: string | undefined;
    server.use(
      mockApi.get("/api/applications/{application_id}", () => current),
      mockApi.post("/api/applications/{application_id}/make-real", ({ params }) => {
        madeReal = String(params.application_id);
        current = { ...application, practice: false };
        return current;
      }),
    );
    const { user } = renderWithProviders(<ApplicationWorkspace id={application.id} />);

    expect(await screen.findByText(/practice run/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Approve" })).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Make this a real application" }));

    await waitFor(() => expect(madeReal).toBe(application.id));
    expect(await screen.findByRole("button", { name: "Approve" })).toBeInTheDocument();
    expect(screen.queryByText(/practice run/)).not.toBeInTheDocument();
  });

  it("withdraws a submitted application after confirming", async () => {
    const { application } = seed({ status: "submitted" });
    let withdrawn: string | undefined;
    server.use(
      mockApi.post("/api/applications/{application_id}/withdraw", ({ params }) => {
        withdrawn = String(params.application_id);
        return { ...application, status: "withdrawn" as const };
      }),
    );
    const { user } = renderWithProviders(<ApplicationWorkspace id={application.id} />);

    await user.click(await screen.findByRole("button", { name: "Withdraw" }));
    const dialog = await screen.findByRole("dialog", { name: "Withdraw this application?" });
    expect(dialog).toHaveTextContent("never holds back applying to this role again");
    expect(withdrawn).toBeUndefined();
    await user.click(within(dialog).getByRole("button", { name: "Withdraw" }));

    await waitFor(() => expect(withdrawn).toBe(application.id));
  });

  it("stops offering a decision once a stuck application is withdrawn", async () => {
    const { application, item } = seed({ status: "needs_human" });
    let withdrawn = false;
    server.use(
      mockApi.post("/api/applications/{application_id}/withdraw", () => {
        withdrawn = true;
        return { ...application, status: "withdrawn" as const };
      }),
      mockApi.get("/api/applications/{application_id}", () => ({
        ...application,
        status: withdrawn ? ("withdrawn" as const) : application.status,
      })),
      // The backend closes the open review along with the application.
      mockApi.get("/api/review-items", () => page(withdrawn ? [] : [item])),
    );
    const { user } = renderWithProviders(<ApplicationWorkspace id={application.id} />);

    await waitFor(() => expect(screen.getByRole("button", { name: "Approve" })).toBeEnabled());
    await user.click(screen.getByRole("button", { name: "Withdraw" }));
    const dialog = await screen.findByRole("dialog", { name: "Withdraw this application?" });
    await user.click(within(dialog).getByRole("button", { name: "Withdraw" }));

    expect(
      await screen.findByText("Nothing waiting on you: this application is withdrawn."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Approve" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Reject" })).toBeDisabled();
  });

  it("rejects with a note", async () => {
    const { application, item } = seed();
    let rejected: { id: string; body: unknown } | undefined;
    server.use(
      mockApi.post("/api/review-items/{item_id}/reject", async ({ params, request }) => {
        rejected = { id: String(params.item_id), body: await request.json() };
        return makeReviewItem({ ...item, status: "rejected" });
      }),
    );
    const { user } = renderWithProviders(<ApplicationWorkspace id={application.id} />);

    await user.click(await screen.findByRole("button", { name: "Reject" }));
    const dialog = await screen.findByRole("dialog", { name: "Reject this application?" });
    await user.type(within(dialog).getByLabelText("Why are you rejecting it?"), "Onsite only");
    await user.click(within(dialog).getByRole("button", { name: "Reject" }));

    await waitFor(() =>
      expect(rejected).toEqual({
        id: item.id,
        body: { notes: "Onsite only", acknowledge_warnings: false, submit_for_real: false },
      }),
    );
    expect(await screen.findByText("Application rejected")).toBeInTheDocument();
  });

  it("holds approval until there is a tailored resume", async () => {
    const { application } = seed({ resume_version_id: null });
    renderWithProviders(<ApplicationWorkspace id={application.id} />);

    expect(await screen.findByText("Needs a tailored resume before approval.")).toBeVisible();
    expect(screen.getByRole("button", { name: "Approve" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Reject" })).toBeEnabled();
  });

  it("explains a version tailored before bullets were recorded", async () => {
    const { application } = seed({}, { tailored: false });
    const { user } = renderWithProviders(<ApplicationWorkspace id={application.id} />);

    await user.click(await screen.findByRole("tab", { name: "Changes" }));
    expect(await screen.findByText(/there is no diff/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "View on master resume" })).toHaveAttribute(
      "href",
      `/resume?version=${application.resume_version_id}`,
    );
  });

  it("re-tailors and reports a conflict", async () => {
    const { application } = seed();
    let calls = 0;
    server.use(
      mockApi.post("/api/applications/{application_id}/tailor", () => {
        calls += 1;
        return calls === 1
          ? { application_id: application.id, queued: true }
          : apiError(409, "conflict", "application is approved, which can't be tailored");
      }),
    );
    const { user } = renderWithProviders(<ApplicationWorkspace id={application.id} />);
    const retailor = await screen.findByRole("button", { name: "Re-tailor" });

    await user.click(retailor);
    expect(await screen.findByText("Re-tailoring queued")).toBeInTheDocument();

    await waitFor(() => expect(retailor).toBeEnabled());
    await user.click(retailor);
    expect(await screen.findByText("Could not re-tailor")).toBeInTheDocument();
  });

  it("says so when tailoring is already queued", async () => {
    const { application } = seed();
    server.use(
      mockApi.post(
        "/api/applications/{application_id}/tailor",
        () => ({ application_id: application.id, queued: false }),
        202,
      ),
    );
    const { user } = renderWithProviders(<ApplicationWorkspace id={application.id} />);

    await user.click(await screen.findByRole("button", { name: "Re-tailor" }));
    expect(await screen.findByText("Already queued")).toBeInTheDocument();
    expect(screen.getByText("A tailoring run is waiting to start.")).toBeInTheDocument();
  });

  it("opens a form a CAPTCHA stopped on the form, ready to finish in a window", async () => {
    const { application } = seed({
      status: "captcha",
      failure_reason: "a CAPTCHA came up after clicking submit, so it didn't go through",
    });
    server.use(
      mockApi.get("/api/applications/{application_id}/prepared", () =>
        makePreparedForm({ application_id: application.id }),
      ),
    );
    renderWithProviders(<ApplicationWorkspace id={application.id} />);

    expect(await screen.findByRole("button", { name: "Finish in a window" })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Form" })).toHaveAttribute("aria-selected", "true");
  });

  it("says so when a hand-off window is already open", async () => {
    const { application } = seed({
      status: "needs_human",
      failure_reason: "a CAPTCHA came up after clicking submit, so it didn't go through",
    });
    server.use(
      mockApi.get("/api/applications/{application_id}/prepared", () =>
        makePreparedForm({ application_id: application.id }),
      ),
      mockApi.post(
        "/api/applications/{application_id}/handoff",
        () => ({ application_id: application.id, queued: false }),
        202,
      ),
    );
    const { user } = renderWithProviders(<ApplicationWorkspace id={application.id} />);

    await user.click(await screen.findByRole("button", { name: "Finish in a window" }));
    expect(await screen.findByText("A window is already open")).toBeInTheDocument();
    expect(screen.getByText("Look for it on your taskbar.")).toBeInTheDocument();
  });

  it("says so when the form is already waiting to be filled in", async () => {
    const { application } = seed({
      status: "needs_human",
      failure_reason: "the sign-in page didn't load",
    });
    server.use(
      mockApi.get("/api/applications/{application_id}/prepared", () =>
        apiError(404, "not_found", "PreparedForm not found"),
      ),
      mockApi.post(
        "/api/applications/{application_id}/prepare",
        () => ({ application_id: application.id, queued: false }),
        202,
      ),
    );
    const { user } = renderWithProviders(<ApplicationWorkspace id={application.id} />);

    const banner = (await screen.findByText("the sign-in page didn't load")).closest(
      "[role=status]",
    ) as HTMLElement;
    await user.click(await within(banner).findByRole("button", { name: "Fill in the form" }));
    // An earlier test's toast can linger in sonner's global store, so look at prepare's own.
    const description = await screen.findByText("The form is waiting to be filled in.");
    const toast = description.closest("[data-sonner-toast]") as HTMLElement;
    expect(within(toast).getByText("Already queued")).toBeInTheDocument();
  });

  it("disables decisions when nothing is waiting for review", async () => {
    const { application } = seed({ status: "submitted" });
    server.use(mockApi.get("/api/review-items", () => page([])));
    renderWithProviders(<ApplicationWorkspace id={application.id} />);

    expect(
      await screen.findByText("Nothing waiting on you: this application is submitted."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Approve" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Reject" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Re-tailor" })).toBeDisabled();
  });

  it("hands a stuck form over to finish in a window", async () => {
    const { application } = seed({
      status: "needs_human",
      failure_reason: "a CAPTCHA came up after clicking submit, so it didn't go through",
    });
    let handedOff: string | undefined;
    server.use(
      mockApi.get("/api/applications/{application_id}/prepared", () =>
        makePreparedForm({ application_id: application.id }),
      ),
      mockApi.post("/api/applications/{application_id}/handoff", ({ params }) => {
        handedOff = String(params.application_id);
        return { application_id: application.id, queued: true };
      }),
    );
    const { user } = renderWithProviders(<ApplicationWorkspace id={application.id} />);

    await user.click(await screen.findByRole("button", { name: "Finish in a window" }));

    await waitFor(() => expect(handedOff).toBe(application.id));
    expect(await screen.findByText("Opening a window on your screen")).toBeInTheDocument();
  });

  it("offers no window to finish in when Teky can't open one here", async () => {
    const { application } = seed({
      status: "needs_human",
      failure_reason: "a CAPTCHA came up after clicking submit, so it didn't go through",
    });
    server.use(
      mockApi.get("/api/settings", () => makeAppSettings({ handoff_available: false })),
      mockApi.get("/api/applications/{application_id}/prepared", () =>
        makePreparedForm({ application_id: application.id }),
      ),
    );
    renderWithProviders(<ApplicationWorkspace id={application.id} />);

    expect(await screen.findByRole("button", { name: "Finish in my Chrome" })).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Finish in a window" })).not.toBeInTheDocument(),
    );
  });

  it("sends a stuck form to the Chrome extension", async () => {
    const { application } = seed({
      status: "needs_human",
      failure_reason: "a CAPTCHA came up after clicking submit, so it didn't go through",
    });
    let sent: string | undefined;
    server.use(
      mockApi.get("/api/applications/{application_id}/prepared", () =>
        makePreparedForm({ application_id: application.id }),
      ),
      mockApi.post("/api/applications/{application_id}/chrome", ({ params }) => {
        sent = String(params.application_id);
        return {
          ...application,
          status: "approved" as const,
          channel: "copilot" as const,
          failure_reason: null,
        };
      }),
    );
    const tab = { opener: window as unknown, location: { href: "" }, close: vi.fn() };
    const open = vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);
    const { user } = renderWithProviders(<ApplicationWorkspace id={application.id} />);

    await user.click(await screen.findByRole("button", { name: "Finish in my Chrome" }));

    await waitFor(() => expect(sent).toBe(application.id));
    expect(open).toHaveBeenCalledWith("", "_blank");
    await waitFor(() => expect(tab.location.href).toBe(application.job.apply_url));
    expect(tab.opener).toBeNull();
    expect(tab.close).not.toHaveBeenCalled();
    expect(await screen.findByText("Opened the posting in a new tab")).toBeInTheDocument();
    open.mockRestore();
  });

  it("closes the tab it opened when the form can't be sent to Chrome", async () => {
    const { application } = seed({
      status: "needs_human",
      failure_reason: "a CAPTCHA came up after clicking submit, so it didn't go through",
    });
    server.use(
      mockApi.get("/api/applications/{application_id}/prepared", () =>
        makePreparedForm({ application_id: application.id }),
      ),
      mockApi.post("/api/applications/{application_id}/chrome", () =>
        apiError(409, "conflict", "Already submitted"),
      ),
    );
    const tab = { opener: window as unknown, location: { href: "" }, close: vi.fn() };
    const open = vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);
    const { user } = renderWithProviders(<ApplicationWorkspace id={application.id} />);

    await user.click(await screen.findByRole("button", { name: "Finish in my Chrome" }));

    await waitFor(() => expect(tab.close).toHaveBeenCalled());
    expect(tab.location.href).toBe("");
    expect(await screen.findByText("Could not send it to Chrome")).toBeInTheDocument();
    open.mockRestore();
  });

  it("asks him to open the posting himself when the browser blocks the new tab", async () => {
    const { application } = seed({
      status: "needs_human",
      failure_reason: "a CAPTCHA came up after clicking submit, so it didn't go through",
    });
    server.use(
      mockApi.get("/api/applications/{application_id}/prepared", () =>
        makePreparedForm({ application_id: application.id }),
      ),
      mockApi.post("/api/applications/{application_id}/chrome", () => ({
        ...application,
        status: "approved" as const,
        channel: "copilot" as const,
        failure_reason: null,
      })),
    );
    const open = vi.spyOn(window, "open").mockReturnValue(null);
    const { user } = renderWithProviders(<ApplicationWorkspace id={application.id} />);

    await user.click(await screen.findByRole("button", { name: "Finish in my Chrome" }));

    expect(await screen.findByText("Ready in your Chrome")).toBeInTheDocument();
    open.mockRestore();
  });

  it("offers only Chrome for a stuck SmartRecruiters form with nothing prepared", async () => {
    const { application } = seed({
      status: "needs_human",
      chrome_only: true,
      failure_reason: "Apply in your own Chrome with the extension",
    });
    server.use(
      mockApi.get("/api/applications/{application_id}/prepared", () =>
        apiError(404, "not_found", "PreparedForm not found"),
      ),
    );
    renderWithProviders(<ApplicationWorkspace id={application.id} />);

    expect(await screen.findByRole("button", { name: "Finish in my Chrome" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Fill in the form" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Finish in a window" })).not.toBeInTheDocument();
  });

  it("tells him to apply to a SmartRecruiters posting himself with the copilot", async () => {
    const posting = "https://jobs.smartrecruiters.com/AcmeWidgets/744000099887766";
    const { application } = seed({
      status: "pending_review",
      channel: "copilot",
      chrome_only: true,
    });
    application.job.apply_url = posting;
    renderWithProviders(<ApplicationWorkspace id={application.id} />);

    const note = await screen.findByText(/Apply yourself with the copilot once you approve it/);
    expect(note).toBeVisible();
    expect(within(note.closest("div")!).getByRole("link", { name: /posting/i })).toHaveAttribute(
      "href",
      posting,
    );
  });

  it("tells him what to do first before the copilot can fill a SmartRecruiters posting", async () => {
    const cases = [
      { status: "approved", channel: "copilot", note: /open the posting in your Chrome, click/ },
      { status: "needs_human", channel: "ats", note: /click Finish in my Chrome first/ },
    ] as const;
    for (const { status, channel, note } of cases) {
      const { application } = seed({ status, channel, chrome_only: true });
      const { unmount } = renderWithProviders(<ApplicationWorkspace id={application.id} />);
      expect(await screen.findByText(note)).toBeVisible();
      unmount();
    }
  });

  it("doesn't tell him to apply to a SmartRecruiters posting that's closed", async () => {
    const { application } = seed({ status: "rejected", channel: "copilot", chrome_only: true });
    renderWithProviders(<ApplicationWorkspace id={application.id} />);

    expect(await screen.findByRole("heading", { level: 1 })).toBeInTheDocument();
    expect(screen.queryByText(/Apply yourself with the copilot/)).not.toBeInTheDocument();
  });

  it("takes a form back from Chrome so it can be finished in a window", async () => {
    const { application } = seed({
      status: "approved",
      channel: "copilot",
      sent_to_chrome: true,
    });
    let current: Application = application;
    let takenBack: string | undefined;
    server.use(
      mockApi.get("/api/applications/{application_id}", () => current),
      mockApi.get("/api/applications/{application_id}/prepared", () =>
        makePreparedForm({ application_id: application.id }),
      ),
      mockApi.delete("/api/applications/{application_id}/chrome", ({ params }) => {
        takenBack = String(params.application_id);
        current = {
          ...application,
          status: "needs_human",
          channel: "ats",
          sent_to_chrome: false,
          failure_reason: "taken back from Chrome to finish with Teky",
        };
        return current;
      }),
    );
    const { user } = renderWithProviders(<ApplicationWorkspace id={application.id} />);

    expect(screen.queryByRole("button", { name: "Finish in a window" })).not.toBeInTheDocument();
    await user.click(await screen.findByRole("button", { name: "Back to Teky" }));

    await waitFor(() => expect(takenBack).toBe(application.id));
    expect(await screen.findByRole("button", { name: "Finish in a window" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Back to Teky" })).not.toBeInTheDocument();
  });

  it("offers to fill the form in again when the extension's form is taken back", async () => {
    const { application } = seed({
      status: "approved",
      channel: "copilot",
      sent_to_chrome: true,
    });
    let current: Application = application;
    let takenBack = false;
    server.use(
      mockApi.get("/api/applications/{application_id}", () => current),
      // Teky drops the form the extension read, which its own window can't fill.
      mockApi.get("/api/applications/{application_id}/prepared", () =>
        takenBack
          ? apiError(404, "not_found", "PreparedForm not found")
          : makePreparedForm({ application_id: application.id, adapter: "extension" }),
      ),
      mockApi.delete("/api/applications/{application_id}/chrome", () => {
        takenBack = true;
        current = {
          ...application,
          status: "needs_human",
          channel: "ats",
          sent_to_chrome: false,
          failure_reason: "taken back from Chrome to finish with Teky",
        };
        return current;
      }),
    );
    const { user } = renderWithProviders(<ApplicationWorkspace id={application.id} />);

    await user.click(await screen.findByRole("button", { name: "Back to Teky" }));

    const banner = (await screen.findByText("taken back from Chrome to finish with Teky")).closest(
      "[role=status]",
    ) as HTMLElement;
    expect(
      await within(banner).findByRole("button", { name: "Fill in the form" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Finish in a window" })).not.toBeInTheDocument();
  });

  it("offers no way back from Chrome once it was submitted there", async () => {
    const { application } = seed({
      status: "submitted",
      channel: "copilot",
      sent_to_chrome: true,
      submitted_at: "2026-10-20T09:00:00Z",
      applied_at: "2026-10-20T09:00:00Z",
    });
    renderWithProviders(<ApplicationWorkspace id={application.id} />);

    expect(
      await screen.findByRole("heading", { level: 1, name: "Backend Engineer" }),
    ).toBeVisible();
    expect(screen.queryByRole("button", { name: "Back to Teky" })).not.toBeInTheDocument();
  });

  it("fills the form in first when there's none to finish in a window", async () => {
    const { application } = seed({
      status: "needs_human",
      failure_reason: "the sign-in page didn't load",
    });
    let prepared: string | undefined;
    server.use(
      mockApi.get("/api/applications/{application_id}/prepared", () =>
        apiError(404, "not_found", "PreparedForm not found"),
      ),
      mockApi.post(
        "/api/applications/{application_id}/prepare",
        ({ params }) => {
          prepared = String(params.application_id);
          return { application_id: application.id, queued: true };
        },
        202,
      ),
    );
    const { user } = renderWithProviders(<ApplicationWorkspace id={application.id} />);

    const banner = (await screen.findByText("the sign-in page didn't load")).closest(
      "[role=status]",
    ) as HTMLElement;
    await user.click(await within(banner).findByRole("button", { name: "Fill in the form" }));
    expect(screen.queryByRole("button", { name: "Finish in a window" })).not.toBeInTheDocument();

    await waitFor(() => expect(prepared).toBe(application.id));
  });

  it("opens a stuck application on its form", async () => {
    const { application } = seed({ status: "needs_human" });
    server.use(
      mockApi.get("/api/settings", () => makeAppSettings()),
      mockApi.get("/api/applications/{application_id}/prepared", () =>
        makePreparedForm({ application_id: application.id }),
      ),
    );
    const { user } = renderWithProviders(<ApplicationWorkspace id={application.id} />);

    expect(await screen.findByRole("tab", { name: "Form" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(await screen.findByRole("region", { name: "Blockers" })).toBeInTheDocument();
    expect(screen.getByRole("note")).toHaveTextContent("Dry run is on.");

    await user.click(screen.getByRole("tab", { name: "Resume" }));
    expect(await screen.findByTitle("Tailored resume PDF")).toBeInTheDocument();
  });

  it("says so when the application doesn't exist", async () => {
    server.use(
      mockApi.get("/api/applications/{application_id}", () =>
        apiError(404, "not_found", "Application 123 not found"),
      ),
    );
    renderWithProviders(<ApplicationWorkspace id="123" />);
    expect(await screen.findByText("This application doesn’t exist.")).toBeInTheDocument();
  });
});

describe("ApplicationWorkspace while Teky works", () => {
  beforeEach(() => vi.useFakeTimers({ shouldAdvanceTime: true }));
  afterEach(() => vi.useRealTimers());

  async function tick(ms = 5_000) {
    await act(() => vi.advanceTimersByTimeAsync(ms));
  }

  it("updates by itself as a stuck form is filled in again", async () => {
    const { application, item } = seed({
      status: "needs_human",
      failure_reason: "1 required question without an answer",
    });
    const stuck = makePreparedForm({ application_id: application.id });
    const filled = makePreparedForm({
      application_id: application.id,
      prepared_at: "2026-10-20T12:03:00Z",
      unanswered: [],
      blockers: [],
      missing_required: [],
      answers: [
        ...stuck.answers,
        makeFormAnswer({ field_key: "#sponsorship", value: "No", source: "answer_bank" }),
      ],
    });
    const review = makeReviewItem({ subject_id: application.id });
    let done = false;
    let polls = 0;
    server.use(
      mockApi.get("/api/settings", () => makeAppSettings()),
      mockApi.get("/api/applications/{application_id}", () => {
        polls += 1;
        return done
          ? {
              ...application,
              status: "pending_review" as const,
              failure_reason: null,
              updated_at: "2026-10-20T12:03:00Z",
            }
          : application;
      }),
      mockApi.get("/api/applications/{application_id}/prepared", () => (done ? filled : stuck)),
      mockApi.get("/api/review-items", () => page(done ? [review] : [item])),
      mockApi.post(
        "/api/applications/{application_id}/prepare",
        () => ({ application_id: application.id, queued: true }),
        202,
      ),
    );
    const { user } = renderWithProviders(<ApplicationWorkspace id={application.id} />);

    await user.click(await screen.findByRole("button", { name: "Fill in the form again" }));
    expect(await screen.findByRole("button", { name: "Filling in the form…" })).toBeDisabled();

    // The worker is still at it: the page keeps checking but nothing has changed.
    await tick();
    expect(screen.getByRole("region", { name: "Blockers" })).toBeInTheDocument();

    done = true;
    await tick();
    expect(await screen.findByText("pending review")).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.queryByRole("region", { name: "Blockers" })).not.toBeInTheDocument(),
    );
    expect(screen.getByRole("button", { name: "Approve" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Fill in the form again" })).toBeEnabled();

    // Settled, so the polling stops.
    const settled = polls;
    await tick(20_000);
    expect(polls).toBe(settled);
  });

  it("follows an ATS approval through to submitted", async () => {
    const { application, item } = seed();
    const steps = ["approved", "submitting", "submitted"] as const;
    let step = -1;
    let polls = 0;
    server.use(
      mockApi.get("/api/applications/{application_id}", () => {
        polls += 1;
        const status = step < 0 ? application.status : steps[Math.min(step, steps.length - 1)];
        return { ...application, status, updated_at: `2026-10-20T12:0${step + 1}:00Z` };
      }),
      mockApi.post("/api/review-items/{item_id}/approve", () => {
        step = 0;
        return makeReviewItem({ ...item, status: "approved" });
      }),
    );
    const { user } = renderWithProviders(<ApplicationWorkspace id={application.id} />);

    await user.click(await screen.findByRole("button", { name: "Approve" }));
    const dialog = await screen.findByRole("dialog", { name: "Approve this application?" });
    await user.click(within(dialog).getByRole("button", { name: "Approve" }));
    expect(await screen.findByText("approved")).toBeInTheDocument();

    step = 1;
    await tick();
    expect(await screen.findByText("submitting")).toBeInTheDocument();
    step = 2;
    await tick();
    expect(await screen.findByText("submitted")).toBeInTheDocument();

    const settled = polls;
    await tick(20_000);
    expect(polls).toBe(settled);
  });

  it("doesn't poll an approved copilot application, which waits on the user", async () => {
    const { application } = seed({ status: "approved", channel: "copilot" });
    let polls = 0;
    server.use(
      mockApi.get("/api/applications/{application_id}", () => {
        polls += 1;
        return application;
      }),
    );
    renderWithProviders(<ApplicationWorkspace id={application.id} />);

    await screen.findByRole("heading", { level: 1, name: "Backend Engineer" });
    await tick(20_000);
    expect(polls).toBe(1);
  });
});
