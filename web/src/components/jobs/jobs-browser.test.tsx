import { screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { makeCompany, makeJob, makeJobDetail, page } from "@/test/fixtures";
import { mockApi } from "@/test/msw";
import { memoryRouter } from "@/test/navigation";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { JobsBrowser } from "./jobs-browser";

vi.mock("next/navigation", () => import("@/test/navigation").then((m) => m.nextNavigationMock));

/** Answers /api/jobs with `total` jobs and records the query of every request. */
function serveJobs(total: number) {
  const requests: URLSearchParams[] = [];
  const company = makeCompany({ name: "Initech" });
  server.use(
    mockApi.get("/api/companies", () => page([company])),
    mockApi.get("/api/jobs", ({ request }) => {
      const query = new URL(request.url).searchParams;
      requests.push(query);
      const offset = Number(query.get("offset"));
      const limit = Number(query.get("limit"));
      const count = Math.max(0, Math.min(limit, total - offset));
      const items = Array.from({ length: count }, (_, i) =>
        makeJob({ title: `Job ${offset + i + 1}`, company_id: company.id }),
      );
      return page(items, { total, limit, offset });
    }),
  );
  return { requests, last: () => requests.at(-1)! };
}

describe("JobsBrowser", () => {
  beforeEach(() => memoryRouter.reset("/jobs"));

  it("queries the API with the filters in the URL", async () => {
    memoryRouter.reset("/jobs?q=rust&min_fit=70&status=closed&page=2");
    const jobs = serveJobs(60);

    renderWithProviders(<JobsBrowser />);

    expect(await screen.findByRole("link", { name: "Job 26" })).toBeInTheDocument();
    expect(Object.fromEntries(jobs.last())).toEqual({
      q: "rust",
      min_fit_score: "0.7",
      status: "closed",
      limit: "25",
      offset: "25",
    });
    expect(screen.getByLabelText("Search titles")).toHaveValue("rust");
    expect(screen.getByText("26–50 of 60")).toBeInTheDocument();
  });

  it("defaults to open jobs and shows company names", async () => {
    const jobs = serveJobs(3);
    renderWithProviders(<JobsBrowser />);

    const row = (await screen.findByRole("link", { name: "Job 1" })).closest("tr")!;
    expect(within(row).getByText("Initech")).toBeInTheDocument();
    expect(jobs.last().get("status")).toBe("open");
    expect(jobs.last().has("q")).toBe(false);
  });

  it("shows every platform a job was seen on", async () => {
    server.use(
      mockApi.get("/api/jobs", () =>
        page([
          makeJob({
            title: "Seen around",
            platforms: ["linkedin", "hiringcafe", "greenhouse"],
            ats_provider: "greenhouse",
          }),
          makeJob({ title: "Only on Handshake", platforms: ["handshake"] }),
          makeJob({ title: "Nowhere", platforms: [] }),
        ]),
      ),
    );
    renderWithProviders(<JobsBrowser />);

    const cells = async (title: string) => {
      const row = (await screen.findByRole("link", { name: title })).closest("tr")!;
      return within(row).getAllByRole("cell").at(4)!;
    };
    expect((await cells("Seen around")).textContent).toBe("LinkedInhiring.cafeGreenhouse");
    expect((await cells("Only on Handshake")).textContent).toBe("Handshake");
    expect((await cells("Nowhere")).textContent).toBe("—");
  });

  it("writes the search to the URL and goes back to the first page", async () => {
    memoryRouter.reset("/jobs?page=3");
    const jobs = serveJobs(80);
    const { user } = renderWithProviders(<JobsBrowser />);
    await screen.findByRole("link", { name: "Job 51" });

    await user.type(screen.getByLabelText("Search titles"), "platform");

    await waitFor(() => expect(memoryRouter.searchParams.get("q")).toBe("platform"));
    expect(memoryRouter.searchParams.has("page")).toBe(false);
    await waitFor(() => expect(jobs.last().get("q")).toBe("platform"));
    expect(jobs.last().get("offset")).toBe("0");
  });

  it("writes the minimum fit to the URL", async () => {
    const jobs = serveJobs(3);
    const { user } = renderWithProviders(<JobsBrowser />);
    await screen.findByRole("link", { name: "Job 1" });

    await user.click(screen.getByRole("combobox", { name: "Minimum fit" }));
    await user.click(screen.getByRole("option", { name: "80%+" }));

    expect(memoryRouter.searchParams.get("min_fit")).toBe("80");
    await waitFor(() => expect(jobs.last().get("min_fit_score")).toBe("0.8"));
  });

  it("shows only described jobs when the toggle is on", async () => {
    memoryRouter.reset("/jobs?page=2");
    const jobs = serveJobs(60);
    const { user } = renderWithProviders(<JobsBrowser />);
    await screen.findByRole("link", { name: "Job 26" });
    const toggle = screen.getByRole("checkbox", { name: "Described only" });
    expect(toggle).not.toBeChecked();
    expect(jobs.last().has("described_only")).toBe(false);

    await user.click(toggle);

    expect(memoryRouter.searchParams.get("described")).toBe("1");
    expect(memoryRouter.searchParams.has("page")).toBe(false);
    await waitFor(() => expect(jobs.last().get("described_only")).toBe("true"));
    expect(jobs.last().get("offset")).toBe("0");
    expect(screen.getByRole("checkbox", { name: "Described only" })).toBeChecked();

    await user.click(screen.getByRole("checkbox", { name: "Described only" }));
    expect(memoryRouter.searchParams.has("described")).toBe(false);
  });

  it("drops Described only when switching to the needs-description view", async () => {
    memoryRouter.reset("/jobs?described=1");
    const jobs = serveJobs(3);
    const { user } = renderWithProviders(<JobsBrowser />);
    await screen.findByRole("link", { name: "Job 1" });
    expect(screen.getByRole("checkbox", { name: "Described only" })).toBeChecked();

    await user.click(screen.getByRole("combobox", { name: "Show" }));
    await user.click(screen.getByRole("option", { name: "Needs description" }));

    expect(memoryRouter.searchParams.has("described")).toBe(false);
    expect(screen.queryByRole("checkbox", { name: "Described only" })).not.toBeInTheDocument();
    await waitFor(() => expect(jobs.last().get("needs_description")).toBe("true"));
    expect(jobs.last().has("described_only")).toBe(false);

    await user.click(screen.getByRole("combobox", { name: "Show" }));
    await user.click(screen.getByRole("option", { name: "All jobs" }));

    expect(await screen.findByRole("checkbox", { name: "Described only" })).not.toBeChecked();
    await waitFor(() => expect(jobs.last().has("needs_description")).toBe(false));
    expect(jobs.last().has("described_only")).toBe(false);
  });

  it("leaves Described only out of a direct needs-description load", async () => {
    memoryRouter.reset("/jobs?view=needs_description&described=1");
    const jobs = serveJobs(1);
    renderWithProviders(<JobsBrowser />);
    await screen.findByRole("link", { name: "Job 1" });

    expect(screen.queryByRole("checkbox", { name: "Described only" })).not.toBeInTheDocument();
    expect(jobs.last().get("needs_description")).toBe("true");
    expect(jobs.last().has("described_only")).toBe(false);
  });

  it("pages through results via the URL", async () => {
    const jobs = serveJobs(30);
    const { user } = renderWithProviders(<JobsBrowser />);
    await screen.findByRole("link", { name: "Job 1" });
    expect(screen.getByRole("button", { name: "Previous" })).toBeDisabled();

    await user.click(screen.getByRole("button", { name: "Next" }));

    expect(memoryRouter.searchParams.get("page")).toBe("2");
    expect(await screen.findByRole("link", { name: "Job 26" })).toBeInTheDocument();
    expect(jobs.last().get("offset")).toBe("25");
    expect(screen.getByRole("button", { name: "Next" })).toBeDisabled();

    await user.click(screen.getByRole("button", { name: "Previous" }));
    expect(memoryRouter.searchParams.has("page")).toBe(false);
    expect(await screen.findByRole("link", { name: "Job 1" })).toBeInTheDocument();
  });

  it("clears every filter at once", async () => {
    memoryRouter.reset("/jobs?q=rust&min_fit=90&status=all&described=1");
    serveJobs(0);
    const { user } = renderWithProviders(<JobsBrowser />);
    expect(await screen.findByText("No jobs match these filters.")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Clear filters" }));

    expect(memoryRouter.searchParams.toString()).toBe("");
    expect(screen.getByLabelText("Search titles")).toHaveValue("");
    expect(screen.getByRole("checkbox", { name: "Described only" })).not.toBeChecked();
    expect(await screen.findByText("No jobs discovered yet.")).toBeInTheDocument();
  });

  it("opens the job when its row is clicked", async () => {
    serveJobs(1);
    const { user } = renderWithProviders(<JobsBrowser />);
    const link = await screen.findByRole("link", { name: "Job 1" });

    await user.click(within(link.closest("tr")!).getByText("Initech"));

    expect(memoryRouter.pathname).toBe(link.getAttribute("href"));
  });

  it("lists the jobs waiting for a description and takes one pasted in", async () => {
    memoryRouter.reset("/jobs?view=needs_description");
    const company = makeCompany({ name: "Initech" });
    const waiting = makeJob({
      title: "Platform Engineer",
      company_id: company.id,
      fit_score: 0.72,
      fit_provisional: true,
      has_description: false,
      description_source: null,
      apply_url: "https://www.linkedin.com/jobs/view/4012345678/",
    });
    const queries: URLSearchParams[] = [];
    let sent: unknown;
    server.use(
      mockApi.get("/api/companies", () => page([company])),
      mockApi.get("/api/jobs", ({ request }) => {
        queries.push(new URL(request.url).searchParams);
        return page([waiting]);
      }),
      mockApi.put("/api/jobs/{job_id}/description", async ({ request }) => {
        sent = await request.json();
        return makeJobDetail({ ...waiting, has_description: true, description: "pasted" });
      }),
    );
    const { user } = renderWithProviders(<JobsBrowser />);

    const row = (await screen.findByRole("link", { name: "Platform Engineer" })).closest("tr")!;
    expect(queries.at(-1)?.get("needs_description")).toBe("true");
    expect(within(row).getByText("provisional")).toBeInTheDocument();
    expect(within(row).getByText("Needs description")).toBeInTheDocument();
    expect(within(row).getByRole("link", { name: /Open listing/ })).toHaveAttribute(
      "href",
      "https://www.linkedin.com/jobs/view/4012345678/",
    );

    await user.click(within(row).getByRole("button", { name: "Add description" }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByRole("link", { name: /Open listing/ })).toHaveAttribute(
      "href",
      "https://www.linkedin.com/jobs/view/4012345678/",
    );
    const save = within(dialog).getByRole("button", { name: "Save description" });
    const box = within(dialog).getByLabelText("Job description");
    await user.type(box, "Too short");
    expect(save).toBeDisabled();
    await user.clear(box);
    await user.click(box);
    await user.paste("You will run the platform. ".repeat(10));
    await user.click(save);

    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(sent).toEqual({ text: "You will run the platform. ".repeat(10), source: "pasted" });
    // Typing in the dialog never counted as a click on the row behind it.
    expect(memoryRouter.pathname).toBe("/jobs");
  });

  it("re-checks the waiting jobs on their companies' own sites", async () => {
    memoryRouter.reset("/jobs?view=needs_description");
    serveJobs(1);
    let rechecked = false;
    server.use(
      mockApi.post("/api/jobs/recheck", () => {
        rechecked = true;
        return { jobs: 132, companies: 97, queued: true };
      }),
    );
    const { user } = renderWithProviders(<JobsBrowser />);

    await user.click(await screen.findByRole("button", { name: "Re-check company sites" }));

    await waitFor(() => expect(rechecked).toBe(true));
    expect(await screen.findByText("Re-checking 132 jobs")).toBeInTheDocument();
  });

  it("rescores the open jobs on request", async () => {
    serveJobs(1);
    let rescored = false;
    server.use(
      mockApi.post("/api/jobs/rescore", () => {
        rescored = true;
        return { jobs: 197, queued: true };
      }),
    );
    const { user } = renderWithProviders(<JobsBrowser />);

    await user.click(await screen.findByRole("button", { name: "Rescore jobs" }));

    await waitFor(() => expect(rescored).toBe(true));
    expect(await screen.findByText("Rescoring 197 jobs")).toBeInTheDocument();
  });
});
