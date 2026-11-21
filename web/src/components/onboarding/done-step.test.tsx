import { configure, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { Onboarding } from "@/lib/api/types";
import { mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { DoneStep } from "./done-step";

configure({ asyncUtilTimeout: 3000 });

function renderStep(onboarding: Omit<Onboarding, "resume_pdf">) {
  server.use(mockApi.get("/api/onboarding", () => ({ ...onboarding, resume_pdf: false })));
  const onGo = vi.fn();
  return { ...renderWithProviders(<DoneStep onGo={onGo} />), onGo };
}

describe("the end of setup", () => {
  it("sends him to each step he skipped", async () => {
    const { user, onGo } = renderStep({
      resume: true,
      profile: true,
      preferences: true,
      gmail: false,
      extension: false,
    });
    const list = await screen.findByRole("list", { name: "Setup checklist" });
    expect(list).toHaveTextContent("Your resume");
    expect(screen.queryByRole("button", { name: /Your resume/ })).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: /Gmail/ }));
    expect(onGo).toHaveBeenCalledWith(6);
    await user.click(screen.getByRole("button", { name: /Browser extension/ }));
    expect(onGo).toHaveBeenCalledWith(7);
  });

  it("sends him to the review queue when everything is done", async () => {
    renderStep({ resume: true, profile: true, preferences: true, gmail: true, extension: true });
    expect(await screen.findByText(/You’re all set/)).toBeVisible();
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Go to your review queue" })).toHaveAttribute(
      "href",
      "/review",
    );
  });

  it("points at the questions and search when they're missing", async () => {
    const { user, onGo } = renderStep({
      resume: false,
      profile: false,
      preferences: false,
      gmail: true,
      extension: true,
    });
    await user.click(await screen.findByRole("button", { name: /Your resume/ }));
    expect(onGo).toHaveBeenCalledWith(1);
    await user.click(screen.getByRole("button", { name: /Your answers/ }));
    expect(onGo).toHaveBeenCalledWith(4);
    await user.click(screen.getByRole("button", { name: /Your search/ }));
    expect(onGo).toHaveBeenCalledWith(5);
  });
});
