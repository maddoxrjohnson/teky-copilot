import { screen } from "@testing-library/react";
import { HttpResponse } from "msw";
import { describe, expect, it } from "vitest";

import type { ApplicationCreate, JobDetail, RoleApplication } from "@/lib/api/types";
import { makeApplication, makeCompany, makeJobDetail } from "@/test/fixtures";
import { apiError, mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { JobDetailView } from "./job-detail";

function serveJob(overrides: Partial<JobDetail> = {}) {
  const job = makeJobDetail({
    title: "Platform Engineer",
    description: "You will own the deploy pipeline.",
    company: makeCompany({ name: "Initech" }),
    ...overrides,
  });
  server.use(mockApi.get("/api/jobs/{job_id}", () => job));
  return job;
}

describe("JobDetailView", () => {
  it("shows the description, company and where the job was seen", async () => {
    const job = serveJob();
    renderWithProviders(<JobDetailView id={job.id} />);

    expect(await screen.findByRole("heading", { name: "Platform Engineer" })).toBeInTheDocument();
    expect(screen.getByText("You will own the deploy pipeline.")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /^Initech ?\(opens in a new tab\)$/ })).toHaveAttribute(
      "href",
      "https://acme.example/careers",
    );
    expect(
      screen.getByRole("link", { name: /^View ?on LinkedIn ?\(opens in a new tab\)$/ }),
    ).toHaveAttribute("href", "https://linkedin.com/jobs/view/123");
  });

  it("creates an application for the job", async () => {
    const job = serveJob();
    let sent: ApplicationCreate | undefined;
    server.use(
      mockApi.post(
        "/api/applications",
        async ({ request }) => {
          sent = (await request.json()) as ApplicationCreate;
          return makeApplication({ id: "app-1", job_id: job.id, status: "matched" });
        },
        201,
      ),
    );
    const { user } = renderWithProviders(<JobDetailView id={job.id} />);

    await user.click(await screen.findByRole("button", { name: "Create application" }));

    expect(await screen.findByText("Application created (matched).")).toBeInTheDocument();
    expect(sent).toEqual({ job_id: job.id });
    expect(screen.queryByRole("button", { name: "Create application" })).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "View application" })).toHaveAttribute(
      "href",
      "/applications/app-1",
    );
  });

  it("says a board-only job goes to the copilot", async () => {
    const job = serveJob();
    server.use(
      mockApi.post(
        "/api/applications",
        () =>
          makeApplication({
            id: "app-2",
            job_id: job.id,
            status: "discovered",
            channel: "copilot",
          }),
        201,
      ),
    );
    const { user } = renderWithProviders(<JobDetailView id={job.id} />);

    await user.click(await screen.findByRole("button", { name: "Create application" }));

    expect(await screen.findByText(/created for the copilot/)).toHaveTextContent(
      "submit it yourself",
    );
  });

  it("mentions an earlier application to the role and still offers to apply again", async () => {
    const earlier: RoleApplication = {
      id: "app-old",
      job_id: "an-earlier-posting",
      status: "submitted",
      channel: "outside",
      outcome: "rejected",
      submitted_at: "2026-10-20T15:00:00Z",
      applied_at: "2026-10-20T15:00:00Z",
      created_at: "2026-10-20T15:00:00Z",
    };
    const job = serveJob({ previous_applications: [earlier] });
    renderWithProviders(<JobDetailView id={job.id} />);

    const note = await screen.findByRole("note");
    expect(note).toHaveTextContent(
      "You applied to this role on Oct 20, 2026 (rejected). You can apply again.",
    );
    expect(screen.getByRole("link", { name: "View application" })).toHaveAttribute(
      "href",
      "/applications/app-old",
    );
    expect(screen.getByRole("button", { name: "Create application" })).toBeEnabled();
  });

  it("doesn't offer a second application while one is on its way", async () => {
    const job = serveJob();
    server.use(
      mockApi.get("/api/jobs/{job_id}", () => ({
        ...job,
        previous_applications: [
          {
            id: "app-now",
            job_id: job.id,
            status: "pending_review" as const,
            channel: "ats" as const,
            outcome: "none" as const,
            submitted_at: null,
            applied_at: null,
            created_at: "2026-10-21T15:00:00Z",
          },
        ],
      })),
    );
    renderWithProviders(<JobDetailView id={job.id} />);

    expect(await screen.findByText(/on its way/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Create application" })).not.toBeInTheDocument();
    expect(screen.queryByRole("note")).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "View application" })).toHaveAttribute(
      "href",
      "/applications/app-now",
    );
  });

  it("offers no application for a closed posting", async () => {
    const job = serveJob({ closed_at: "2026-10-20T12:00:00Z" });
    renderWithProviders(<JobDetailView id={job.id} />);

    expect(await screen.findByText("This posting has closed.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Create application" })).not.toBeInTheDocument();
  });

  it("still links to an application on its way after the posting closed", async () => {
    const job = serveJob({ closed_at: "2026-10-20T12:00:00Z" });
    server.use(
      mockApi.get("/api/jobs/{job_id}", () => ({
        ...job,
        previous_applications: [
          {
            id: "app-now",
            job_id: job.id,
            status: "matched" as const,
            channel: "ats" as const,
            outcome: "none" as const,
            submitted_at: null,
            applied_at: null,
            created_at: "2026-10-19T15:00:00Z",
          },
        ],
      })),
    );
    renderWithProviders(<JobDetailView id={job.id} />);

    expect(await screen.findByText(/on its way/)).toBeInTheDocument();
    expect(screen.queryByText("This posting has closed.")).not.toBeInTheDocument();
  });

  it("links to the application the job already has", async () => {
    const job = serveJob();
    server.use(
      mockApi.post("/api/applications", () =>
        HttpResponse.json(
          {
            detail: `job ${job.id} already has an application`,
            code: "conflict",
            application_id: "app-9",
          },
          { status: 409 },
        ),
      ),
    );
    const { user } = renderWithProviders(<JobDetailView id={job.id} />);

    await user.click(await screen.findByRole("button", { name: "Create application" }));

    expect(await screen.findByText("Already has an application.")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "View application" })).toHaveAttribute(
      "href",
      "/applications/app-9",
    );
    expect(screen.queryByText("Could not create application")).not.toBeInTheDocument();
  });

  it("falls back to the list when the conflict doesn't name the application", async () => {
    const job = serveJob();
    server.use(
      mockApi.post("/api/applications", () =>
        apiError(409, "conflict", `job ${job.id} already has an application`),
      ),
    );
    const { user } = renderWithProviders(<JobDetailView id={job.id} />);

    await user.click(await screen.findByRole("button", { name: "Create application" }));

    expect(await screen.findByRole("link", { name: "View applications" })).toHaveAttribute(
      "href",
      "/applications",
    );
  });

  it("reports other failures and lets you try again", async () => {
    const job = serveJob();
    server.use(
      mockApi.post("/api/applications", () => apiError(500, "internal", "Database is down")),
    );
    const { user } = renderWithProviders(<JobDetailView id={job.id} />);

    await user.click(await screen.findByRole("button", { name: "Create application" }));

    expect(await screen.findByText("Could not create application")).toBeInTheDocument();
    expect(screen.getByText("Database is down")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create application" })).toBeEnabled();
  });

  it("shows a not-found state for an unknown job", async () => {
    server.use(
      mockApi.get("/api/jobs/{job_id}", () => apiError(404, "not_found", "Job not found")),
    );
    renderWithProviders(<JobDetailView id="00000000-0000-4000-8000-999999999999" />);

    expect(await screen.findByRole("alert")).toHaveTextContent("Job not found");
    expect(screen.getByRole("link", { name: "All jobs" })).toHaveAttribute("href", "/jobs");
  });

  it("asks for a description before a job from an alert can be applied to", async () => {
    const job = makeJobDetail({
      title: "Platform Engineer",
      description: null,
      has_description: false,
      fit_provisional: true,
      fit_score: 0.64,
    });
    server.use(mockApi.get("/api/jobs/{job_id}", () => job));
    renderWithProviders(<JobDetailView id={job.id} />);

    expect(await screen.findByLabelText("Job description")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Create application" })).not.toBeInTheDocument();
    expect(screen.getAllByText("provisional")).not.toHaveLength(0);
    expect(screen.getByRole("button", { name: "Save description" })).toBeDisabled();
  });

  it("shows a cut-short preview while the job waits for its full description", async () => {
    const teaser = "Build and run backend services in Python, with tests and small releases…";
    const job = makeJobDetail({
      description: teaser,
      description_source: "snippet",
      has_description: false,
      fit_provisional: true,
      fit_score: 0.64,
    });
    server.use(mockApi.get("/api/jobs/{job_id}", () => job));
    renderWithProviders(<JobDetailView id={job.id} />);

    expect(await screen.findByText(teaser)).toBeInTheDocument();
    expect(screen.getByText("Preview")).toBeInTheDocument();
    expect(screen.getByLabelText("Job description")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Create application" })).not.toBeInTheDocument();
    expect(screen.queryByText(/The alert only named this job/)).not.toBeInTheDocument();
  });

  it("offers no paste box for a job without a provisional score", async () => {
    // Ruled out by its title, or already held by an application made before.
    const job = makeJobDetail({
      description: null,
      has_description: false,
      fit_provisional: false,
      fit_score: 0,
    });
    server.use(mockApi.get("/api/jobs/{job_id}", () => job));
    renderWithProviders(<JobDetailView id={job.id} />);

    expect(
      await screen.findByText("No description was captured for this posting."),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText("Job description")).not.toBeInTheDocument();
  });
});
