import { screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { makeAppSettings, makeSavedQuestion, makeSavedQuestions } from "@/test/fixtures";
import { mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { AnswersBanner } from "./answers-banner";

const navigation = vi.hoisted(() => ({ pathname: "/review" }));

vi.mock("next/navigation", () => ({ usePathname: () => navigation.pathname }));

const open = (id: string) => makeSavedQuestion({ id });

/** Serves the questions; the returned check resolves once the banner has fetched them. */
function serve(questions = [open("a"), open("b"), open("c")], latest = 1) {
  let served = false;
  server.use(
    mockApi.get("/api/answers/questions", () => {
      served = true;
      return makeSavedQuestions(questions, latest);
    }),
  );
  return () => vi.waitFor(() => expect(served).toBe(true));
}

const TEXT = "3 questions Teky keeps getting stuck on. Answer them once →";

describe("AnswersBanner", () => {
  beforeEach(() => {
    navigation.pathname = "/review";
    localStorage.clear();
  });

  it("counts the unanswered questions and links to the page", async () => {
    serve();
    renderWithProviders(<AnswersBanner />);
    expect(await screen.findByRole("link", { name: TEXT })).toHaveAttribute(
      "href",
      "/settings/answers",
    );
  });

  it("stays hidden once dismissed until a newer question arrives", async () => {
    serve();
    const { user, unmount } = renderWithProviders(<AnswersBanner />);
    await user.click(await screen.findByRole("button", { name: "Dismiss" }));
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    unmount();

    const fetched = serve();
    renderWithProviders(<AnswersBanner />);
    await fetched();
    expect(screen.queryByRole("status")).not.toBeInTheDocument();

    serve([open("a"), open("b"), open("c")], 2);
    renderWithProviders(<AnswersBanner />);
    expect(await screen.findByRole("link", { name: TEXT })).toBeVisible();
  });

  it("is hidden when nothing is left to answer", async () => {
    const answered = makeSavedQuestion({ status: "answered", answer: "No" });
    const asked = makeSavedQuestion({ id: "b", status: "ask_each_time" });
    const fetched = serve([answered, asked]);
    renderWithProviders(<AnswersBanner />);
    await fetched();
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it("is hidden in the demo", async () => {
    let fetched = false;
    server.use(
      mockApi.get("/api/settings", () => {
        fetched = true;
        return makeAppSettings({ demo: true });
      }),
    );
    serve();
    renderWithProviders(<AnswersBanner />);
    await vi.waitFor(() => expect(fetched).toBe(true));
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it.each(["/settings/answers", "/onboarding"])("is hidden on %s", async (pathname) => {
    navigation.pathname = pathname;
    const fetched = serve();
    renderWithProviders(<AnswersBanner />);
    await fetched();
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });
});
