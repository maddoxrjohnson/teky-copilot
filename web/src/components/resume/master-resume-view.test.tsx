import { screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { makeMasterResume } from "@/test/fixtures";
import { mockApi } from "@/test/msw";
import { memoryRouter } from "@/test/navigation";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { MasterResumeView } from "./master-resume-view";

vi.mock("next/navigation", () => import("@/test/navigation").then((m) => m.nextNavigationMock));

describe("MasterResumeView", () => {
  beforeEach(() => {
    memoryRouter.reset("/resume");
    server.use(mockApi.get("/api/resume/master", () => makeMasterResume()));
  });

  it("renders each fact with its id", async () => {
    renderWithProviders(<MasterResumeView />);

    const fact = (await screen.findByText("Cut p99 latency by 40%")).closest("li")!;
    expect(fact).toHaveAttribute("data-fact-id", "acme-latency");
    expect(fact).toHaveTextContent("acme-latency");
    expect(screen.getByRole("heading", { name: /Software Engineer Intern/ })).toBeInTheDocument();
    expect(screen.getByText("TypeScript, Python")).toBeInTheDocument();
  });

  it("highlights the facts a resume version used", async () => {
    memoryRouter.reset("/resume?version=11111111-1111-4111-8111-111111111111");
    server.use(
      mockApi.get("/api/resume-versions/{version_id}", ({ params }) => ({
        id: String(params.version_id),
        job_id: null,
        source_fact_ids: ["acme-latency"],
        verified: true,
        created_at: "2026-10-19T12:00:00Z",
        updated_at: "2026-10-19T12:00:00Z",
      })),
    );
    renderWithProviders(<MasterResumeView />);

    expect(await screen.findByText(/Highlighting the 1 facts/)).toBeInTheDocument();
    expect(screen.getByText("Cut p99 latency by 40%").closest("li")).toHaveTextContent(
      /^Used in this version:/,
    );
    expect(screen.getByText("Ran the on-call rotation").closest("li")).not.toHaveTextContent(
      /Used in this version/,
    );
  });
});
