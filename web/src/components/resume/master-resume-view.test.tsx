import { configure, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { MasterResume } from "@/lib/api/types";
import { queryKeys } from "@/lib/queries/keys";
import { makeAppSettings, makeMasterResume, makeResumeVersion } from "@/test/fixtures";
import { mockApi } from "@/test/msw";
import { memoryRouter } from "@/test/navigation";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { MasterResumeView } from "./master-resume-view";

vi.mock("next/navigation", () => import("@/test/navigation").then((m) => m.nextNavigationMock));

configure({ asyncUtilTimeout: 5000 });

function servePuts() {
  const puts: MasterResume[] = [];
  server.use(
    mockApi.put("/api/resume/master", async ({ request }) => {
      const body = (await request.json()) as MasterResume;
      puts.push(body);
      return body;
    }),
  );
  return puts;
}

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
      mockApi.get("/api/resume-versions/{version_id}", ({ params }) =>
        makeResumeVersion({
          id: String(params.version_id),
          source_fact_ids: ["acme-latency"],
          created_at: "2026-10-19T12:00:00Z",
        }),
      ),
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

  it("links each job to adding more detail", async () => {
    renderWithProviders(<MasterResumeView />);

    expect(await screen.findByRole("link", { name: "Add more detail with Teky" })).toHaveAttribute(
      "href",
      "/resume/build",
    );
    expect(
      screen.getByRole("link", { name: "Add more detail to Software Engineer Intern at Acme" }),
    ).toHaveAttribute("href", "/resume/build?role=exp-acme");
  });

  it("saves an edited bullet with its id and tags", async () => {
    const puts = servePuts();
    const { user } = renderWithProviders(<MasterResumeView />);

    await user.click(await screen.findByRole("button", { name: "Edit: Cut p99 latency by 40%" }));
    const text = screen.getByRole("textbox", { name: "Bullet text" });
    await user.clear(text);
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    await user.paste(" Cut p99 latency by 45% ");
    await user.click(screen.getByRole("button", { name: "Save" }));

    // Wait for the box to close first: its own text matches until then.
    await waitFor(() =>
      expect(screen.queryByRole("textbox", { name: "Bullet text" })).not.toBeInTheDocument(),
    );
    expect(screen.getByText("Cut p99 latency by 45%").closest("li")).toBeVisible();
    const master = makeMasterResume();
    expect(puts).toEqual([
      {
        ...master,
        experience: [
          {
            ...master.experience[0],
            bullets: [
              { id: "acme-latency", text: "Cut p99 latency by 45%", tags: ["perf"] },
              master.experience[0].bullets[1],
            ],
          },
        ],
      },
    ]);
    expect(screen.queryByRole("textbox", { name: "Bullet text" })).not.toBeInTheDocument();
  });

  it("removes a bullet", async () => {
    const puts = servePuts();
    const { user } = renderWithProviders(<MasterResumeView />);

    await user.click(await screen.findByRole("button", { name: "Edit: Ran the on-call rotation" }));
    await user.click(screen.getByRole("button", { name: "Remove" }));

    await vi.waitFor(() => expect(puts).toHaveLength(1));
    const master = makeMasterResume();
    expect(puts[0]).toEqual({
      ...master,
      experience: [{ ...master.experience[0], bullets: [master.experience[0].bullets[0]] }],
    });
    expect(await screen.findByText("Line removed")).toBeVisible();
    expect(screen.queryByText("Ran the on-call rotation")).not.toBeInTheDocument();
    // Focus moves to the line before the removed one instead of dropping to the page.
    await waitFor(() =>
      expect(screen.getByText("Cut p99 latency by 40%").closest("li")).toHaveFocus(),
    );
  });

  it("focuses the box on Edit and goes back to Edit on Cancel", async () => {
    const { user } = renderWithProviders(<MasterResumeView />);

    await user.click(await screen.findByRole("button", { name: "Edit: Cut p99 latency by 40%" }));
    await waitFor(() => expect(screen.getByRole("textbox", { name: "Bullet text" })).toHaveFocus());
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Edit: Cut p99 latency by 40%" })).toHaveFocus(),
    );
  });

  it("opens one line at a time", async () => {
    const { user } = renderWithProviders(<MasterResumeView />);

    await user.click(await screen.findByRole("button", { name: "Edit: Cut p99 latency by 40%" }));
    await user.click(screen.getByRole("button", { name: "Edit: Ran the on-call rotation" }));

    const boxes = screen.getAllByRole("textbox", { name: "Bullet text" });
    expect(boxes).toHaveLength(1);
    expect(boxes[0]).toHaveValue("Ran the on-call rotation");
    expect(screen.getByRole("button", { name: "Edit: Cut p99 latency by 40%" })).toBeVisible();
  });

  it("saves over the server's latest resume, not the one on screen", async () => {
    const puts = servePuts();
    const { user } = renderWithProviders(<MasterResumeView />);
    await user.click(await screen.findByRole("button", { name: "Edit: Ran the on-call rotation" }));

    const master = makeMasterResume();
    const newer = { ...master, skills: { Languages: ["TypeScript", "Python", "Go"] } };
    server.use(mockApi.get("/api/resume/master", () => newer));
    await user.click(screen.getByRole("button", { name: "Remove" }));

    await vi.waitFor(() => expect(puts).toHaveLength(1));
    expect(puts[0]).toEqual({
      ...newer,
      experience: [{ ...master.experience[0], bullets: [master.experience[0].bullets[0]] }],
    });
  });

  it("keeps the last bullet of a job", async () => {
    const master = makeMasterResume();
    server.use(
      mockApi.get("/api/resume/master", () => ({
        ...master,
        experience: [{ ...master.experience[0], bullets: [master.experience[0].bullets[0]] }],
      })),
    );
    const { user } = renderWithProviders(<MasterResumeView />);

    await user.click(await screen.findByRole("button", { name: "Edit: Cut p99 latency by 40%" }));
    expect(screen.getByRole("button", { name: "Remove" })).toBeDisabled();
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("textbox")).not.toBeInTheDocument();
  });

  it("is read-only in the demo", async () => {
    server.use(mockApi.get("/api/settings", () => makeAppSettings({ demo: true })));
    const { queryClient } = renderWithProviders(<MasterResumeView />);

    const fact = (await screen.findByText("Cut p99 latency by 40%")).closest("li")!;
    await vi.waitFor(() => expect(queryClient.getQueryData(queryKeys.settings)).toBeDefined());
    expect(within(fact).queryByRole("button")).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /Add more detail/ })).not.toBeInTheDocument();
  });
});
