import { screen, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { Application, ResumeVersion } from "@/lib/api/types";
import {
  makeApplication,
  makeEvent,
  makeMasterResume,
  makePreferences,
  makeResumeVersion,
} from "@/test/fixtures";
import { apiError, mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { ResumePanel } from "./resume-panel";

function seed({
  version = {},
  application = {},
  master = true,
  uploaded = true,
}: {
  version?: Partial<ResumeVersion> | null;
  application?: Partial<Application>;
  master?: boolean;
  uploaded?: boolean;
} = {}) {
  const resume = makeResumeVersion(version ?? {});
  const app = makeApplication({
    resume_version_id: version === null ? null : resume.id,
    ...application,
  });
  const sent: unknown[] = [];
  let fetched = 0;
  server.use(
    mockApi.get("/api/resume-versions/{version_id}", () => resume),
    mockApi.get("/api/preferences", () => makePreferences()),
    mockApi.get("/api/resume/master", () =>
      master ? makeMasterResume() : apiError(404, "not_found", "no master resume"),
    ),
    mockApi.get("/api/resume/import", () => ({
      status: uploaded ? ("ready" as const) : ("none" as const),
      uploaded_at: null,
      error: null,
      master: null,
      profile: null,
      warnings: [],
      confirmed: false,
    })),
    mockApi.get("/api/applications/{application_id}", () => {
      fetched += 1;
      return app;
    }),
    mockApi.put("/api/applications/{application_id}/resume-mode", async ({ request }) => {
      const body = (await request.json()) as { mode: "as_is" | "tailored" | null };
      sent.push(body);
      return {
        application_id: app.id,
        resume_mode: body.mode,
        effective_mode: body.mode ?? "tailored",
        queued: true,
        updated_at: app.updated_at,
      };
    }),
  );
  return { app, sent, fetches: () => fetched };
}

describe("ResumePanel", () => {
  it("shows an original resume as the PDF alone, and can switch to tailored", async () => {
    const { app, sent } = seed({ version: { original: true } });
    const { user } = renderWithProviders(<ResumePanel application={app} events={[]} />);

    expect(await screen.findByText("Your resume, unchanged")).toBeInTheDocument();
    expect(screen.getByTitle("Your resume PDF")).toBeInTheDocument();
    expect(screen.queryByRole("tab", { name: "Changes" })).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "View on master resume" })).not.toBeInTheDocument();
    expect(screen.queryByText("Verified readable")).not.toBeInTheDocument();

    const button = screen.getByRole("button", { name: "Switch to tailored" });
    await waitFor(() => expect(button).toBeEnabled());
    await user.click(button);

    await waitFor(() => expect(sent).toEqual([{ mode: "tailored" }]));
  });

  it("can't switch to tailored without a master resume, and says why", async () => {
    const { app } = seed({ version: { original: true }, master: false });
    renderWithProviders(<ResumePanel application={app} events={[]} />);

    expect(
      await screen.findByText("Teky has no master resume to tailor from yet."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Switch to tailored" })).toBeDisabled();
  });

  it("offers a tailored resume's owner their own resume instead", async () => {
    const { app, sent } = seed();
    const { user } = renderWithProviders(<ResumePanel application={app} events={[]} />);

    expect(await screen.findByText("Verified readable")).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Changes" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "View on master resume" })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Use my resume as it is" }));

    await waitFor(() => expect(sent).toEqual([{ mode: "as_is" }]));
  });

  it("leaves the choice alone once the resume is settled", async () => {
    const { app } = seed({ application: { status: "approved" } });
    renderWithProviders(<ResumePanel application={app} events={[]} />);

    expect(await screen.findByText("Verified readable")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Use my resume as it is" }),
    ).not.toBeInTheDocument();
  });

  it("can't use the resume as it is before one is uploaded, and says why", async () => {
    const { app } = seed({ uploaded: false });
    renderWithProviders(<ResumePanel application={app} events={[]} />);

    expect(await screen.findByText("Upload your resume in Settings first.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Use my resume as it is" })).toBeDisabled();
  });

  it("offers the resume as it is when tailoring left no resume", async () => {
    const { app, sent } = seed({ version: null, application: { status: "needs_human" } });
    const { user } = renderWithProviders(<ResumePanel application={app} events={[]} />);

    const button = await screen.findByRole("button", { name: "Use my resume as it is" });
    await waitFor(() => expect(button).toBeEnabled());
    await user.click(button);

    await waitFor(() => expect(sent).toEqual([{ mode: "as_is" }]));
  });

  it("follows an as-is preference when the application has no choice of its own", async () => {
    const { app } = seed({ version: null, application: { status: "needs_human" } });
    server.use(mockApi.get("/api/preferences", () => makePreferences({ resume_mode: "as_is" })));
    renderWithProviders(<ResumePanel application={app} events={[]} />);

    expect(await screen.findByText("Your resume isn't attached yet.")).toBeInTheDocument();
    expect(screen.queryByText(/Re-tailor to generate/)).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Use my resume as it is" }),
    ).not.toBeInTheDocument();
  });

  it("lets the application's own choice win over an as-is preference", async () => {
    const { app } = seed({
      version: null,
      application: { status: "needs_human", resume_mode: "tailored" },
    });
    server.use(mockApi.get("/api/preferences", () => makePreferences({ resume_mode: "as_is" })));
    renderWithProviders(<ResumePanel application={app} events={[]} />);

    expect(await screen.findByText(/Re-tailor to generate/)).toBeInTheDocument();
  });

  it("tailors, as the worker does, when the preferences can't be read", async () => {
    const { app } = seed({ version: null, application: { status: "needs_human" } });
    server.use(mockApi.get("/api/preferences", () => apiError(404, "not_found", "no preferences")));
    renderWithProviders(<ResumePanel application={app} events={[]} />);

    expect(await screen.findByText(/Re-tailor to generate/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Use my resume as it is" })).toBeInTheDocument();
  });

  it("says what an application waiting for an upload is waiting for", async () => {
    const { app } = seed({
      version: null,
      application: { status: "matched", resume_mode: "as_is" },
      uploaded: false,
    });
    const events = [
      makeEvent({
        entity_id: app.id,
        kind: "tailoring_skipped",
        payload: { reason: "no resume uploaded yet: upload one in Settings" },
      }),
    ];
    renderWithProviders(<ResumePanel application={app} events={events} />);

    expect(
      await screen.findByText("no resume uploaded yet: upload one in Settings."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Re-tailor to generate/)).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Use my resume as it is" }),
    ).not.toBeInTheDocument();
  });
});
