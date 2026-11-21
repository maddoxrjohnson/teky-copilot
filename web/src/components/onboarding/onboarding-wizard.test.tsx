import { configure, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { Onboarding, ResumeImport } from "@/lib/api/types";
import { memoryRouter } from "@/test/navigation";
import { makeMasterResume, makePreferences, makeProfile, makeResumeImport } from "@/test/fixtures";
import { apiError, mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { resetProgressStore } from "../resume/build-progress";
import { OnboardingWizard } from "./onboarding-wizard";

vi.mock("next/navigation", () => import("@/test/navigation").then((m) => m.nextNavigationMock));

configure({ asyncUtilTimeout: 3000 });

function serve({
  imported = makeResumeImport(),
  master = false,
  profile = false,
  preferences = false,
  gmail = false,
  extension = false,
}: {
  imported?: ResumeImport;
  master?: boolean;
  profile?: boolean;
  preferences?: boolean;
  gmail?: boolean;
  extension?: boolean;
}) {
  const onboarding: Onboarding = {
    resume: master || imported.status !== "none",
    profile,
    preferences,
    gmail,
    extension,
    resume_pdf: false,
  };
  server.use(
    mockApi.get("/api/onboarding", () => onboarding),
    mockApi.get("/api/resume/import", () => imported),
    mockApi.get("/api/resume/master", () =>
      master
        ? makeMasterResume()
        : apiError(404, "not_found", "no master resume; see resume/example.yaml"),
    ),
    mockApi.get("/api/profile", () =>
      profile ? makeProfile() : apiError(404, "profile_missing", "no profile"),
    ),
    mockApi.get("/api/preferences", () =>
      preferences ? makePreferences() : apiError(404, "preferences_missing", "no preferences"),
    ),
  );
}

async function currentStep() {
  return (await screen.findByRole("heading", { name: /^Step \d of 8/ })).textContent;
}

afterEach(() => {
  vi.restoreAllMocks();
  window.history.replaceState(null, "", "/");
  window.localStorage.clear();
  resetProgressStore();
  memoryRouter.reset();
});

describe("which step the wizard opens on", () => {
  it("starts with the upload when there is no resume at all", async () => {
    serve({});
    renderWithProviders(<OnboardingWizard />);
    expect(await currentStep()).toBe("Step 1 of 8: Your resume");
  });

  it("stays on the upload while the resume is still being read", async () => {
    serve({ imported: makeResumeImport({ status: "reading" }) });
    renderWithProviders(<OnboardingWizard />);
    expect(await currentStep()).toBe("Step 1 of 8: Your resume");
  });

  it("opens the review when a read resume hasn't been saved", async () => {
    serve({
      imported: makeResumeImport({ status: "ready", master: makeMasterResume() }),
    });
    renderWithProviders(<OnboardingWizard />);
    expect(await currentStep()).toBe("Step 2 of 8: Check what Teky read");
  });

  it("opens the questions once the resume is saved", async () => {
    serve({ master: true });
    renderWithProviders(<OnboardingWizard />);
    expect(await currentStep()).toBe("Step 4 of 8: A few questions");
  });

  it("opens the search once the profile is saved", async () => {
    serve({ master: true, profile: true });
    renderWithProviders(<OnboardingWizard />);
    expect(await currentStep()).toBe("Step 5 of 8: What you’re looking for");
  });

  it("opens Gmail once the search is saved", async () => {
    serve({ master: true, profile: true, preferences: true });
    renderWithProviders(<OnboardingWizard />);
    expect(await currentStep()).toBe("Step 6 of 8: Gmail");
  });

  it("opens the extension once Gmail is connected", async () => {
    serve({ master: true, profile: true, preferences: true, gmail: true });
    renderWithProviders(<OnboardingWizard />);
    expect(await currentStep()).toBe("Step 7 of 8: Browser extension");
  });

  it("shows the checklist when everything is done", async () => {
    serve({ master: true, profile: true, preferences: true, gmail: true, extension: true });
    renderWithProviders(<OnboardingWizard />);
    expect(await currentStep()).toBe("Step 8 of 8: Done");
    expect(screen.getByRole("link", { name: "Go to your review queue" })).toHaveAttribute(
      "href",
      "/review",
    );
  });

  it("opens the upload when linked to it, even once everything is done", async () => {
    memoryRouter.reset("/onboarding?step=resume");
    serve({ master: true, profile: true, preferences: true, gmail: true, extension: true });
    renderWithProviders(<OnboardingWizard />);
    expect(await currentStep()).toBe("Step 1 of 8: Your resume");
  });

  it("ignores a step it doesn't know", async () => {
    memoryRouter.reset("/onboarding?step=gmail");
    serve({ master: true, profile: true, preferences: true, gmail: true, extension: true });
    renderWithProviders(<OnboardingWizard />);
    expect(await currentStep()).toBe("Step 8 of 8: Done");
  });

  it("reviews a new upload that wasn't checked yet, over the saved resume", async () => {
    const draft = makeMasterResume({
      contact: { ...makeMasterResume().contact, name: "Drafted Name" },
    });
    serve({
      master: true,
      profile: true,
      preferences: true,
      imported: makeResumeImport({ status: "ready", master: draft, confirmed: false }),
    });
    renderWithProviders(<OnboardingWizard />);
    expect(await currentStep()).toBe("Step 2 of 8: Check what Teky read");
    expect(await screen.findByDisplayValue("Drafted Name")).toBeVisible();
  });

  it("skips a read resume that was already checked", async () => {
    serve({
      master: true,
      imported: makeResumeImport({ status: "ready", master: makeMasterResume(), confirmed: true }),
    });
    renderWithProviders(<OnboardingWizard />);
    expect(await currentStep()).toBe("Step 4 of 8: A few questions");
  });

  it("says so and tidies the address when Google sends him back", async () => {
    window.history.replaceState(null, "", "/onboarding?gmail=connected");
    serve({ master: true, profile: true, preferences: true, gmail: true });
    renderWithProviders(<OnboardingWizard />);
    expect(await currentStep()).toBe("Step 7 of 8: Browser extension");
    expect(await screen.findByText("Gmail is connected")).toBeVisible();
    expect(window.location.search).toBe("");
  });

  it("goes back to any earlier step", async () => {
    serve({ master: true, profile: true, preferences: true, gmail: true, extension: true });
    const { user } = renderWithProviders(<OnboardingWizard />);

    await currentStep();
    await user.click(screen.getByRole("button", { name: "2. Check what Teky read" }));
    expect(await currentStep()).toBe("Step 2 of 8: Check what Teky read");

    await user.click(screen.getByRole("button", { name: "Back" }));
    expect(await currentStep()).toBe("Step 1 of 8: Your resume");
    expect(
      await screen.findByRole("button", { name: "Keep my current resume" }),
    ).toBeInTheDocument();
  });

  it("moves focus to the new step's heading, but not on first load", async () => {
    serve({ master: true, profile: true, preferences: true, gmail: true, extension: true });
    const { user } = renderWithProviders(<OnboardingWizard />);

    const first = await screen.findByRole("heading", { name: /^Step 8 of 8/ });
    expect(first).not.toHaveFocus();

    await user.click(screen.getByRole("button", { name: "4. A few questions" }));

    expect(await screen.findByRole("heading", { name: /^Step 4 of 8/ })).toHaveFocus();
  });
});

describe("the step that adds detail per role", () => {
  function serveTwoJobs() {
    const base = makeMasterResume();
    const globex = {
      id: "exp-globex",
      org: "Globex",
      role: "Support Analyst",
      location: null,
      start: "Jan 2024",
      end: "Apr 2025",
      bullets: [],
    };
    server.use(
      mockApi.get("/api/resume/master", () =>
        makeMasterResume({ experience: [base.experience[0], globex] }),
      ),
    );
  }

  it("follows keeping the current resume, and can be skipped", async () => {
    memoryRouter.reset("/onboarding?step=resume");
    serve({ master: true });
    const { user } = renderWithProviders(<OnboardingWizard />);

    await user.click(await screen.findByRole("button", { name: "Keep my current resume" }));
    expect(await currentStep()).toBe("Step 3 of 8: Add detail per role");
    expect(await screen.findByText("Job 1 of 1")).toBeVisible();

    await user.click(screen.getByRole("button", { name: "Skip for now" }));
    expect(await currentStep()).toBe("Step 4 of 8: A few questions");
  });

  it("goes back to the review", async () => {
    serve({ master: true });
    const { user } = renderWithProviders(<OnboardingWizard />);

    await currentStep();
    await user.click(screen.getByRole("button", { name: "3. Add detail per role" }));
    expect(await currentStep()).toBe("Step 3 of 8: Add detail per role");
    await user.click(screen.getByRole("button", { name: "Back" }));
    expect(await currentStep()).toBe("Step 2 of 8: Check what Teky read");
  });

  it("moves between jobs without leaving setup", async () => {
    memoryRouter.reset("/onboarding");
    serve({ master: true });
    serveTwoJobs();
    const { user } = renderWithProviders(<OnboardingWizard />);

    await currentStep();
    await user.click(screen.getByRole("button", { name: "3. Add detail per role" }));
    await user.click(await screen.findByRole("button", { name: "Next job" }));
    expect(await screen.findByText("Job 2 of 2")).toBeVisible();
    expect(await currentStep()).toBe("Step 3 of 8: Add detail per role");
    expect(memoryRouter.pathname).toBe("/onboarding");
    expect(memoryRouter.searchParams.get("role")).toBeNull();
  });

  it("follows saving the review", async () => {
    serve({ imported: makeResumeImport({ status: "ready", master: makeMasterResume() }) });
    server.use(
      mockApi.put("/api/resume/master", async ({ request }) => (await request.json()) as never),
    );
    const { user } = renderWithProviders(<OnboardingWizard />);

    expect(await currentStep()).toBe("Step 2 of 8: Check what Teky read");
    await user.click(await screen.findByRole("button", { name: "Next" }));
    expect(await currentStep()).toBe("Step 3 of 8: Add detail per role");
  });

  it("says Next instead of Skip once bullets are added", async () => {
    serve({ master: true });
    server.use(
      mockApi.put("/api/resume/master", async ({ request }) => (await request.json()) as never),
    );
    window.localStorage.setItem(
      "teky.resume-build.v1",
      JSON.stringify({
        current: "exp-acme",
        roles: {
          "exp-acme": {
            answers: [{ question: "What did you build?", answer: "A billing dashboard" }],
            nothingMore: false,
            proposals: [{ text: "Built a billing dashboard", decision: "keep" }],
            dropped: [],
          },
        },
      }),
    );
    const { user } = renderWithProviders(<OnboardingWizard />);

    await currentStep();
    await user.click(screen.getByRole("button", { name: "3. Add detail per role" }));
    expect(await screen.findByRole("button", { name: "Skip for now" })).toBeVisible();
    await user.click(await screen.findByRole("button", { name: "Add 1 bullet to this job" }));

    await user.click(await screen.findByRole("button", { name: "Next" }));
    expect(await currentStep()).toBe("Step 4 of 8: A few questions");
  }, 20_000);
});
