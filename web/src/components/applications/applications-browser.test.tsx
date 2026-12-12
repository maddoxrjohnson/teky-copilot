import { screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { makeApplication, page } from "@/test/fixtures";
import { mockApi } from "@/test/msw";
import { memoryRouter } from "@/test/navigation";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { ApplicationsBrowser } from "./applications-browser";

vi.mock("next/navigation", () => import("@/test/navigation").then((m) => m.nextNavigationMock));

/** Answers /api/applications with `total` rows whose jobs are titled by position. */
function serveApplications(total: number) {
  const requests: URLSearchParams[] = [];
  let jobRequests = 0;
  server.use(
    mockApi.get("/api/applications", ({ request }) => {
      const query = new URL(request.url).searchParams;
      requests.push(query);
      const offset = Number(query.get("offset"));
      const limit = Number(query.get("limit"));
      const count = Math.max(0, Math.min(limit, total - offset));
      const items = Array.from({ length: count }, (_, i) => {
        const application = makeApplication();
        const job = {
          ...application.job,
          title: `Role ${offset + i + 1}`,
          company_name: "Initech",
        };
        return { ...application, job };
      });
      return page(items, { total, limit, offset });
    }),
    mockApi.get("/api/jobs/{job_id}", () => {
      jobRequests += 1;
      return new Response(null, { status: 500 });
    }),
  );
  return { last: () => requests.at(-1)!, jobRequests: () => jobRequests };
}

describe("ApplicationsBrowser", () => {
  beforeEach(() => memoryRouter.reset("/applications"));

  it("names how each application went in", async () => {
    server.use(
      mockApi.get("/api/applications", () =>
        page([
          makeApplication({ channel: "ats" }),
          makeApplication({ channel: "copilot" }),
          makeApplication({ channel: "outside", status: "submitted" }),
        ]),
      ),
    );
    renderWithProviders(<ApplicationsBrowser />);

    expect(await screen.findByRole("cell", { name: "Applied yourself" })).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "ATS" })).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "Copilot" })).toBeInTheDocument();
  });

  it("shows where each job is, or a dash when the job names no place", async () => {
    const somewhere = makeApplication();
    const nowhere = makeApplication();
    server.use(
      mockApi.get("/api/applications", () =>
        page([
          { ...somewhere, job: { ...somewhere.job, location: "Madison, WI" } },
          { ...nowhere, job: { ...nowhere.job, location: null } },
        ]),
      ),
    );
    renderWithProviders(<ApplicationsBrowser />);

    expect(await screen.findByRole("cell", { name: "Madison, WI" })).toBeInTheDocument();
    expect(screen.getByRole("columnheader", { name: "Location" })).toBeInTheDocument();
    expect(screen.getByRole("cell", { name: "—" })).toBeInTheDocument();
  });

  it("filters by status through the URL and goes back to page 1", async () => {
    memoryRouter.reset("/applications?page=2");
    const applications = serveApplications(30);
    const { user } = renderWithProviders(<ApplicationsBrowser />);

    expect(await screen.findByRole("link", { name: "Role 26" })).toBeInTheDocument();
    expect(applications.last().get("offset")).toBe("25");

    await user.click(screen.getByRole("combobox", { name: "Status" }));
    await user.click(screen.getByRole("option", { name: "pending review" }));

    expect(memoryRouter.searchParams.get("status")).toBe("pending_review");
    expect(memoryRouter.searchParams.get("page")).toBeNull();
    await waitFor(() =>
      expect(Object.fromEntries(applications.last())).toEqual({
        status: "pending_review",
        limit: "25",
        offset: "0",
      }),
    );
  });

  it("filters to forms a CAPTCHA stopped", async () => {
    const applications = serveApplications(1);
    const { user } = renderWithProviders(<ApplicationsBrowser />);

    await user.click(await screen.findByRole("combobox", { name: "Status" }));
    await user.click(screen.getByRole("option", { name: "captcha" }));

    await waitFor(() => expect(applications.last().get("status")).toBe("captcha"));
  });

  it("shows practice runs only when asked, through the URL", async () => {
    memoryRouter.reset("/applications?page=2");
    const applications = serveApplications(30);
    const { user } = renderWithProviders(<ApplicationsBrowser />);

    expect(await screen.findByRole("link", { name: "Role 26" })).toBeInTheDocument();
    expect(applications.last().get("practice")).toBeNull();

    await user.click(screen.getByRole("combobox", { name: "Show" }));
    await user.click(screen.getByRole("option", { name: "Practice runs" }));

    expect(memoryRouter.searchParams.get("practice")).toBe("true");
    expect(memoryRouter.searchParams.get("page")).toBeNull();
    await waitFor(() =>
      expect(Object.fromEntries(applications.last())).toEqual({
        practice: "true",
        limit: "25",
        offset: "0",
      }),
    );
  });

  it("says when there are no practice runs", async () => {
    memoryRouter.reset("/applications?practice=true");
    serveApplications(0);
    renderWithProviders(<ApplicationsBrowser />);

    expect(await screen.findByText("No practice runs.")).toBeInTheDocument();
  });

  it("pages with Next and Previous", async () => {
    serveApplications(30);
    const { user } = renderWithProviders(<ApplicationsBrowser />);
    const pages = await screen.findByRole("navigation", { name: "Applications pages" });

    expect(within(pages).getByText("1–25 of 30")).toBeInTheDocument();
    await user.click(within(pages).getByRole("button", { name: "Next" }));
    expect(memoryRouter.searchParams.get("page")).toBe("2");
    expect(await screen.findByText("26–30 of 30")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Previous" }));
    expect(memoryRouter.searchParams.get("page")).toBeNull();
  });

  it("moves an out-of-range page back to the last real one", async () => {
    memoryRouter.reset("/applications?page=99");
    serveApplications(30);
    renderWithProviders(<ApplicationsBrowser />);

    expect(await screen.findByText("26–30 of 30")).toBeInTheDocument();
    expect(memoryRouter.searchParams.get("page")).toBe("2");
  });

  it("names the status when there's nothing to show", async () => {
    memoryRouter.reset("/applications?status=needs_human");
    serveApplications(0);
    renderWithProviders(<ApplicationsBrowser />);

    expect(await screen.findByText("No needs human applications.")).toBeInTheDocument();
  });

  it("carries the list's filters into each application's link, to come back to them", async () => {
    memoryRouter.reset("/applications?status=pending_review&page=2");
    serveApplications(30);
    renderWithProviders(<ApplicationsBrowser />);

    const link = await screen.findByRole("link", { name: "Role 26" });
    const href = new URL(link.getAttribute("href")!, "http://localhost");
    expect(href.pathname).toMatch(/^\/applications\/[^/]+$/);
    expect(href.searchParams.get("from")).toBe("status=pending_review&page=2");
  });

  it("links plainly to an application when the list has no filters", async () => {
    serveApplications(1);
    renderWithProviders(<ApplicationsBrowser />);

    const link = await screen.findByRole("link", { name: "Role 1" });
    expect(link.getAttribute("href")).toMatch(/^\/applications\/[^/?]+$/);
  });

  it("names each row's job from the list alone", async () => {
    const applications = serveApplications(2);
    renderWithProviders(<ApplicationsBrowser />);

    const row = (await screen.findByRole("link", { name: "Role 1" })).closest("tr")!;
    expect(within(row).getByText("Initech")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Role 2" })).toBeInTheDocument();
    expect(applications.jobRequests()).toBe(0);
  });
});
