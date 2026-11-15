import { configure, screen, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { MasterResume, Onboarding, Preferences } from "@/lib/api/types";
import { tailoringReadiness } from "@/lib/master-resume";
import { queryKeys } from "@/lib/queries/keys";
import { makeAppSettings, makeMasterResume, makePreferences } from "@/test/fixtures";
import { apiError, mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { ResumeModeCard } from "./resume-mode-card";

configure({ asyncUtilTimeout: 5000 });

const DONE: Onboarding = {
  resume: true,
  profile: true,
  preferences: true,
  gmail: true,
  extension: true,
  resume_pdf: true,
};

const oneLine = makeMasterResume({
  experience: [
    {
      ...makeMasterResume().experience[0],
      id: "exp-acme",
      org: "Acme",
      role: "Business Analyst",
      bullets: [{ id: "acme-1", text: "Ran the weekly report", tags: [] }],
    },
  ],
});

function serve({
  preferences = makePreferences(),
  master = makeMasterResume() as MasterResume | null,
  onboarding = DONE,
  demo = false,
}: {
  preferences?: Preferences;
  master?: MasterResume | null;
  onboarding?: Onboarding;
  demo?: boolean;
} = {}) {
  const puts: Preferences[] = [];
  server.use(
    mockApi.get("/api/preferences", () => preferences),
    mockApi.get("/api/settings", () => makeAppSettings({ demo })),
    mockApi.get("/api/onboarding", () => onboarding),
    mockApi.get("/api/resume/master", () =>
      master ? master : apiError(404, "not_found", "no master resume; see resume/example.yaml"),
    ),
    mockApi.put("/api/preferences", async ({ request }) => {
      const body = (await request.json()) as Preferences;
      puts.push(body);
      return body;
    }),
  );
  return puts;
}

describe("ResumeModeCard", () => {
  it("shows tailoring and switches to the PDF from fresh preferences", async () => {
    serve();
    const { user } = renderWithProviders(<ResumeModeCard />);
    expect(
      await screen.findByText("A resume tailored to each job from your master resume"),
    ).toBeVisible();
    expect(screen.getByText(/resumes already made stay as they are/)).toBeVisible();

    // Saved from another tab after the page loaded: the switch must keep it.
    const elsewhere = makePreferences({ titles: ["Data Analyst"], min_fit_score: 0.7 });
    const puts = serve({ preferences: elsewhere });
    const button = await screen.findByRole("button", { name: "Switch to your uploaded PDF" });
    await waitFor(() => expect(button).toBeEnabled());
    await user.click(button);

    await waitFor(() => expect(puts).toHaveLength(1));
    expect(puts[0]).toEqual({ ...elsewhere, resume_mode: "as_is" });
    expect(await screen.findByText("Resumes will be your uploaded PDF")).toBeVisible();
    expect(await screen.findByText("Your uploaded PDF, sent as it is")).toBeVisible();
  });

  it("switches back to tailoring when the master is ready", async () => {
    const puts = serve({ preferences: makePreferences({ resume_mode: "as_is" }) });
    const { user } = renderWithProviders(<ResumeModeCard />);
    expect(await screen.findByText("Your uploaded PDF, sent as it is")).toBeVisible();
    const button = await screen.findByRole("button", { name: "Switch to tailored resumes" });
    await waitFor(() => expect(button).toBeEnabled());
    await user.click(button);
    await waitFor(() => expect(puts).toHaveLength(1));
    expect(puts[0]).toEqual(makePreferences({ resume_mode: "tailored" }));
  });

  it.each([
    {
      name: "with no jobs in the master",
      master: makeMasterResume({ experience: [] }),
      reason: "Your master resume has no jobs, so Teky can’t tailor from it yet.",
      link: null,
    },
    {
      name: "when a job has 1 line",
      master: oneLine,
      reason: "Add at least 2 lines to Business Analyst at Acme first.",
      link: { name: "Add more detail", href: "/resume/build?role=exp-acme" },
    },
    {
      name: "with no master",
      master: null,
      reason: "You have no master resume yet.",
      link: { name: "Upload your resume", href: "/onboarding?step=resume" },
    },
  ])("won't tailor $name", async ({ master, reason, link }) => {
    serve({ preferences: makePreferences({ resume_mode: "as_is" }), master });
    renderWithProviders(<ResumeModeCard />);
    expect(await screen.findByText(reason, { exact: false })).toBeVisible();
    expect(screen.getByRole("button", { name: "Switch to tailored resumes" })).toBeDisabled();
    if (link) {
      expect(screen.getByRole("link", { name: link.name })).toHaveAttribute("href", link.href);
    } else {
      expect(screen.queryByRole("link")).not.toBeInTheDocument();
    }
  });

  it("says when the master can't be read", async () => {
    serve({ preferences: makePreferences({ resume_mode: "as_is" }) });
    server.use(
      mockApi.get("/api/resume/master", () =>
        apiError(500, "internal_server_error", "master.yaml: experience must be a list"),
      ),
    );
    renderWithProviders(<ResumeModeCard />);
    expect(
      await screen.findByText(/Couldn’t read your master resume: master.yaml: experience/),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Switch to tailored resumes" })).toBeDisabled();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });

  it("won't send the PDF when none was uploaded", async () => {
    serve({ onboarding: { ...DONE, resume_pdf: false } });
    renderWithProviders(<ResumeModeCard />);
    expect(await screen.findByText(/No resume PDF is uploaded yet/)).toBeVisible();
    expect(screen.getByText(/you don’t need to go past the upload/)).toBeVisible();
    expect(screen.getByRole("button", { name: "Switch to your uploaded PDF" })).toBeDisabled();
    expect(screen.getByRole("link", { name: "Upload your resume" })).toHaveAttribute(
      "href",
      "/onboarding?step=resume",
    );
  });

  it("says when it can't check for the PDF", async () => {
    serve();
    server.use(
      mockApi.get("/api/onboarding", () => apiError(500, "internal_server_error", "disk error")),
    );
    renderWithProviders(<ResumeModeCard />);
    expect(
      await screen.findByText("Couldn’t check for your uploaded PDF: disk error"),
    ).toBeVisible();
    expect(screen.getByRole("button", { name: "Switch to your uploaded PDF" })).toBeDisabled();
  });

  it("keeps the switch off while checking", async () => {
    serve();
    server.use(mockApi.get("/api/onboarding", () => new Promise<never>(() => {})));
    renderWithProviders(<ResumeModeCard />);
    const button = await screen.findByRole("button", { name: "Switch to your uploaded PDF" });
    expect(button).toBeDisabled();
    expect(screen.queryByText(/uploaded yet/)).not.toBeInTheDocument();
  });

  it("says when the PDF mode has no PDF to send", async () => {
    serve({
      preferences: makePreferences({ resume_mode: "as_is" }),
      onboarding: { ...DONE, resume_pdf: false },
    });
    renderWithProviders(<ResumeModeCard />);
    expect(
      await screen.findByText(/none is uploaded yet, so applications are waiting for one/),
    ).toBeVisible();
    expect(screen.queryByText("Your uploaded PDF, sent as it is")).not.toBeInTheDocument();
    expect(await screen.findByRole("link", { name: "Upload your resume" })).toHaveAttribute(
      "href",
      "/onboarding?step=resume",
    );
    const button = screen.getByRole("button", { name: "Switch to tailored resumes" });
    await waitFor(() => expect(button).toBeEnabled());
  });

  it("says to save the check step too when there's no master yet", async () => {
    serve({ preferences: makePreferences({ resume_mode: "as_is" }), master: null });
    renderWithProviders(<ResumeModeCard />);
    expect(await screen.findByText(/then save the next step, Check what Teky read/)).toBeVisible();
  });

  it("links the upload once when there's neither a PDF nor a master", async () => {
    serve({
      preferences: makePreferences({ resume_mode: "as_is" }),
      master: null,
      onboarding: { ...DONE, resume_pdf: false },
    });
    renderWithProviders(<ResumeModeCard />);
    expect(
      await screen.findByText("You have no master resume yet.", { exact: false }),
    ).toBeVisible();
    expect(screen.getAllByRole("link", { name: "Upload your resume" })).toHaveLength(1);
    expect(screen.getByText(/then save the next step, Check what Teky read/)).toBeVisible();
  });

  it("shows the mode but no switch in the demo", async () => {
    serve({ demo: true });
    const { queryClient } = renderWithProviders(<ResumeModeCard />);
    expect(
      await screen.findByText("A resume tailored to each job from your master resume"),
    ).toBeVisible();
    await waitFor(() => expect(queryClient.getQueryData(queryKeys.settings)).toBeDefined());
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
    expect(screen.queryByText(/switched on its own page/)).not.toBeInTheDocument();
  });

  it("says nothing about saving preferences in the demo", async () => {
    serve({ demo: true });
    server.use(
      mockApi.get("/api/preferences", () =>
        apiError(404, "preferences_missing", "preferences.yaml not found"),
      ),
    );
    const { queryClient } = renderWithProviders(<ResumeModeCard />);
    await waitFor(() => expect(queryClient.getQueryData(queryKeys.settings)).toBeDefined());
    await waitFor(() =>
      expect(queryClient.getQueryState(queryKeys.preferences)?.status).toBe("error"),
    );
    expect(screen.queryByText(/Until search preferences are saved/)).not.toBeInTheDocument();
  });

  it("shows a failed save", async () => {
    serve();
    server.use(
      mockApi.put("/api/preferences", () =>
        apiError(500, "write_failed", "preferences.yaml couldn't be written"),
      ),
    );
    const { user } = renderWithProviders(<ResumeModeCard />);
    const button = await screen.findByRole("button", { name: "Switch to your uploaded PDF" });
    await waitFor(() => expect(button).toBeEnabled());
    await user.click(button);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "preferences.yaml couldn't be written",
    );
    expect(button).toBeEnabled();
  });
});

describe("tailoringReadiness", () => {
  it("is ready when every job has 2 lines", () => {
    expect(tailoringReadiness(makeMasterResume())).toEqual({ ok: true });
  });

  it("names the first job that falls short", () => {
    expect(tailoringReadiness(oneLine)).toEqual({
      ok: false,
      reason: "Add at least 2 lines to Business Analyst at Acme first",
      roleId: "exp-acme",
    });
  });
});
