import { configure, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { Onboarding } from "@/lib/api/types";
import { makeAppSettings } from "@/test/fixtures";
import { apiError, mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { OnboardingRedirect } from "./onboarding-redirect";

configure({ asyncUtilTimeout: 3000 });

const navigation = vi.hoisted(() => ({ pathname: "/review", replace: vi.fn() }));

vi.mock("next/navigation", () => ({
  usePathname: () => navigation.pathname,
  useRouter: () => ({ replace: navigation.replace }),
}));

const NEW: Onboarding = {
  resume: false,
  profile: false,
  preferences: false,
  gmail: false,
  extension: false,
  resume_pdf: false,
};

// How many times each check was fetched.
let fetched = { onboarding: 0, settings: 0 };

function serve(onboarding: Onboarding, demo = false) {
  server.use(
    mockApi.get("/api/onboarding", () => {
      fetched.onboarding += 1;
      return onboarding;
    }),
    mockApi.get("/api/settings", () => {
      fetched.settings += 1;
      return makeAppSettings({ demo });
    }),
  );
}

// Lets both queries settle, then checks nothing was done.
async function settled() {
  await waitFor(() => {
    expect(fetched.onboarding).toBeGreaterThan(0);
    expect(fetched.settings).toBeGreaterThan(0);
  });
  await new Promise((resolve) => setTimeout(resolve, 50));
}

beforeEach(() => {
  navigation.pathname = "/review";
  navigation.replace.mockReset();
  sessionStorage.clear();
  fetched = { onboarding: 0, settings: 0 };
});

afterEach(() => vi.restoreAllMocks());

describe("sending a new user to setup", () => {
  it("opens the wizard while the profile or search is missing", async () => {
    serve({ ...NEW, resume: true, profile: true });
    renderWithProviders(<OnboardingRedirect />);
    await waitFor(() => expect(navigation.replace).toHaveBeenCalledWith("/onboarding"));
  });

  it("only does it once in a tab, so a broken file can't lock him out", async () => {
    serve(NEW);
    const first = renderWithProviders(<OnboardingRedirect />);
    await waitFor(() => expect(navigation.replace).toHaveBeenCalledTimes(1));
    first.unmount();

    renderWithProviders(<OnboardingRedirect />);
    await settled();
    expect(navigation.replace).toHaveBeenCalledTimes(1);
  });

  it("still does it only once when the browser keeps no storage", async () => {
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    serve(NEW);
    const { rerender } = renderWithProviders(<OnboardingRedirect />);
    await waitFor(() => expect(navigation.replace).toHaveBeenCalledTimes(1));
    navigation.pathname = "/jobs";
    rerender(<OnboardingRedirect />);
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(navigation.replace).toHaveBeenCalledTimes(1);
  });

  it("leaves a set-up Teky alone", async () => {
    serve({ ...NEW, resume: true, profile: true, preferences: true });
    renderWithProviders(<OnboardingRedirect />);
    await settled();
    expect(navigation.replace).not.toHaveBeenCalled();
  });

  it("never sends the demo to setup", async () => {
    serve(NEW, true);
    renderWithProviders(<OnboardingRedirect />);
    await settled();
    expect(navigation.replace).not.toHaveBeenCalled();
  });

  it("does nothing on the wizard itself", async () => {
    navigation.pathname = "/onboarding";
    serve(NEW);
    renderWithProviders(<OnboardingRedirect />);
    await settled();
    expect(navigation.replace).not.toHaveBeenCalled();
  });

  it("does nothing on the answers page the wizard opens in a new tab", async () => {
    navigation.pathname = "/settings/answers";
    serve({ ...NEW, resume: true, profile: true });
    renderWithProviders(<OnboardingRedirect />);
    await settled();
    expect(navigation.replace).not.toHaveBeenCalled();
  });

  it("does nothing when the setup check fails", async () => {
    serve(NEW);
    server.use(
      mockApi.get("/api/onboarding", () => {
        fetched.onboarding += 1;
        return apiError(500, "internal", "boom");
      }),
    );
    renderWithProviders(<OnboardingRedirect />);
    await settled();
    expect(navigation.replace).not.toHaveBeenCalled();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});
