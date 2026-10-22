import { screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { API_URL } from "@/lib/api/client";
import type { CopilotQueued } from "@/lib/api/types";
import { apiError, mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { CopilotQueue } from "./copilot-queue";

const ID = "00000000-0000-4000-8000-00000000c0f1";

function queued(overrides: Partial<CopilotQueued> = {}): CopilotQueued {
  return {
    application_id: ID,
    job: {
      title: "Junior Python Developer",
      company: "Copperleaf Health",
      location: "Cleveland, OH",
      url: "https://app.joinhandshake.com/jobs/123456",
      platform: "handshake",
    },
    resume_pdf_url: "/api/resume-versions/v1/pdf",
    approved_at: "2026-10-20T12:00:00Z",
    ...overrides,
  };
}

describe("CopilotQueue", () => {
  it("lists approved copilot applications with plain links the user opens", async () => {
    server.use(mockApi.get("/api/copilot/waiting", () => [queued()]));
    renderWithProviders(<CopilotQueue />);

    const row = await screen.findByRole("listitem", {
      name: "Junior Python Developer at Copperleaf Health",
    });
    expect(screen.getByRole("heading", { name: "Copilot queue" })).toBeInTheDocument();
    expect(row).toHaveTextContent("Handshake");
    const listing = within(row).getByRole("link", { name: /Open listing/ });
    expect(listing).toHaveAttribute("href", "https://app.joinhandshake.com/jobs/123456");
    expect(listing).toHaveAttribute("target", "_blank");
    expect(
      within(row).getByRole("link", { name: /^Resume PDF ?\(opens in a new tab\)$/ }),
    ).toHaveAttribute("href", `${API_URL}/api/resume-versions/v1/pdf`);
    expect(within(row).getByRole("link", { name: "Junior Python Developer" })).toHaveAttribute(
      "href",
      `/applications/${ID}`,
    );
  });

  it("marks an application submitted only after the user confirms", async () => {
    let waiting = [queued()];
    let marked: unknown;
    let contentType: string | null = null;
    server.use(
      mockApi.get("/api/copilot/waiting", () => waiting),
      mockApi.post("/api/copilot/waiting/{application_id}/submitted", ({ params, request }) => {
        marked = params.application_id;
        contentType = request.headers.get("content-type");
        waiting = [];
        return {
          application_id: ID,
          status: "submitted" as const,
          submitted_at: "2026-10-20T12:05:00Z",
          applied_at: "2026-10-20T12:05:00Z",
        };
      }),
    );
    const { user } = renderWithProviders(<CopilotQueue />);

    await user.click(await screen.findByRole("button", { name: "Mark submitted" }));
    const confirm = await screen.findByRole("dialog", { name: "Did you submit it?" });
    await user.click(within(confirm).getByRole("button", { name: "Not yet" }));
    expect(marked).toBeUndefined();

    await user.click(screen.getByRole("button", { name: "Mark submitted" }));
    await user.click(
      within(await screen.findByRole("dialog")).getByRole("button", { name: "I submitted it" }),
    );

    expect(await screen.findByText("Marked as submitted")).toBeInTheDocument();
    expect(marked).toBe(ID);
    expect(contentType).toBe("application/json");
    await waitFor(() =>
      expect(screen.queryByRole("heading", { name: "Copilot queue" })).not.toBeInTheDocument(),
    );
  });

  it("hides itself when nothing is waiting and has no PDF link without a PDF", async () => {
    server.use(mockApi.get("/api/copilot/waiting", () => [queued({ resume_pdf_url: null })]));
    renderWithProviders(<CopilotQueue />);

    await screen.findByRole("heading", { name: "Copilot queue" });
    expect(screen.queryByRole("link", { name: /Resume PDF/ })).not.toBeInTheDocument();
  });

  it("reports a failed load", async () => {
    server.use(mockApi.get("/api/copilot/waiting", () => apiError(500, "boom", "Database down")));
    renderWithProviders(<CopilotQueue />);

    expect(await screen.findByRole("alert")).toHaveTextContent("Database down");
  });
});
