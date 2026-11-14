import { configure, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { Onboarding, ResumeImport } from "@/lib/api/types";
import { makeMasterResume, makePreferences, makeProfile, makeResumeImport } from "@/test/fixtures";
import { apiError, mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { OnboardingWizard } from "./onboarding-wizard";

configure({ asyncUtilTimeout: 3000 });

function serve({
  imported = makeResumeImport(),
  master = false,
  profile = false,
  preferences = false,
}: {
  imported?: ResumeImport;
  master?: boolean;
  profile?: boolean;
  preferences?: boolean;
}) {
  const onboarding: Onboarding = {
    resume: master || imported.status !== "none",
    profile,
    preferences,
    gmail: false,
    extension: false,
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
  return (await screen.findByRole("heading", { name: /^Step \d of 4/ })).textContent;
}

describe("which step the wizard opens on", () => {
  it("starts with the upload when there is no resume at all", async () => {
    serve({});
    renderWithProviders(<OnboardingWizard />);
    expect(await currentStep()).toBe("Step 1 of 4: Your resume");
  });

  it("stays on the upload while the resume is still being read", async () => {
    serve({ imported: makeResumeImport({ status: "reading" }) });
    renderWithProviders(<OnboardingWizard />);
    expect(await currentStep()).toBe("Step 1 of 4: Your resume");
  });

  it("opens the review when a read resume hasn't been saved", async () => {
    serve({
      imported: makeResumeImport({ status: "ready", master: makeMasterResume() }),
    });
    renderWithProviders(<OnboardingWizard />);
    expect(await currentStep()).toBe("Step 2 of 4: Check what Teky read");
  });

  it("opens the questions once the resume is saved", async () => {
    serve({ master: true });
    renderWithProviders(<OnboardingWizard />);
    expect(await currentStep()).toBe("Step 3 of 4: A few questions");
  });

  it("opens the search once the profile is saved", async () => {
    serve({ master: true, profile: true });
    renderWithProviders(<OnboardingWizard />);
    expect(await currentStep()).toBe("Step 4 of 4: What you’re looking for");
    expect(screen.queryByText(/You’re set up so far/)).not.toBeInTheDocument();
  });

  it("shows the last step with a note when everything is done", async () => {
    serve({ master: true, profile: true, preferences: true });
    renderWithProviders(<OnboardingWizard />);
    expect(await currentStep()).toBe("Step 4 of 4: What you’re looking for");
    expect(screen.getByText(/You’re set up so far/)).toBeVisible();
  });

  it("goes back to any earlier step", async () => {
    serve({ master: true, profile: true, preferences: true });
    const { user } = renderWithProviders(<OnboardingWizard />);

    await currentStep();
    await user.click(screen.getByRole("button", { name: "2. Check what Teky read" }));
    expect(await currentStep()).toBe("Step 2 of 4: Check what Teky read");

    await user.click(screen.getByRole("button", { name: "Back" }));
    expect(await currentStep()).toBe("Step 1 of 4: Your resume");
    expect(
      await screen.findByRole("button", { name: "Keep my current resume" }),
    ).toBeInTheDocument();
  });

  it("moves focus to the new step's heading, but not on first load", async () => {
    serve({ master: true, profile: true, preferences: true });
    const { user } = renderWithProviders(<OnboardingWizard />);

    const first = await screen.findByRole("heading", { name: /^Step 4 of 4/ });
    expect(first).not.toHaveFocus();

    await user.click(screen.getByRole("button", { name: "3. A few questions" }));

    expect(await screen.findByRole("heading", { name: /^Step 3 of 4/ })).toHaveFocus();
  });
});
