import { configure, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { Onboarding } from "@/lib/api/types";
import { mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { ExtensionStep } from "./extension-step";

configure({ asyncUtilTimeout: 3000 });

const SET_UP: Onboarding = {
  resume: true,
  profile: true,
  preferences: true,
  gmail: true,
  extension: false,
  resume_pdf: false,
};

function renderStep(extension: boolean) {
  let paired = extension;
  server.use(
    mockApi.get("/api/onboarding", () => ({ ...SET_UP, extension: paired })),
    mockApi.post("/api/copilot/pairings", () => {
      paired = true;
      return {
        id: "11111111-1111-4111-8111-111111111111",
        label: null,
        created_at: "2026-11-13T09:00:00Z",
        token: "one-time-token",
        connection_code: "eyJ2IjoxfQ",
      };
    }),
  );
  const props = { onNext: vi.fn(), onBack: vi.fn() };
  return { ...renderWithProviders(<ExtensionStep {...props} />), props };
}

describe("pairing the browser extension", () => {
  it("pairs and shows the one-time token once", async () => {
    const { user } = renderStep(false);
    expect(await screen.findByText(/fills in job applications/)).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Pair the extension" }));
    expect(await screen.findByLabelText("Connection code")).toHaveValue("eyJ2IjoxfQ");
    expect(screen.getByText("Advanced")).toBeVisible();
    expect(await screen.findByText("Paired")).toBeVisible();
    expect(screen.getByRole("button", { name: "Next" })).toBeVisible();
  });

  it("links the extension in the Chrome Web Store and says how to install it", async () => {
    renderStep(false);
    const link = await screen.findByRole("link", { name: /Chrome Web Store/ });
    expect(link).toHaveAttribute(
      "href",
      "https://chromewebstore.google.com/detail/teky-copilot/ajhmepdlddpcmblfhkaehlehncpfcgpa",
    );
    const steps = screen.getByRole("list", { name: "Install steps" });
    expect(steps).toHaveTextContent("Add to Chrome");
    expect(steps).toHaveTextContent("Pair the extension");
  });

  it("can be skipped, or left to go back", async () => {
    const { user, props } = renderStep(false);
    await user.click(await screen.findByRole("button", { name: "Skip for now" }));
    expect(props.onNext).toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Back" }));
    expect(props.onBack).toHaveBeenCalled();
  });

  it("says when a browser is already paired", async () => {
    const { user, props } = renderStep(true);
    expect(await screen.findByText("Paired")).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Next" }));
    expect(props.onNext).toHaveBeenCalled();
  });
});
