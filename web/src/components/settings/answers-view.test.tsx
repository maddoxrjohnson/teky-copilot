import { screen, within } from "@testing-library/react";
import { HttpResponse } from "msw";
import { describe, expect, it, vi } from "vitest";

import type { SavedAnswerIn, SavedQuestion } from "@/lib/api/types";
import { makeAppSettings, makeSavedQuestion, makeSavedQuestions } from "@/test/fixtures";
import { mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { AnswersView } from "./answers-view";

const FORMER = makeSavedQuestion({
  id: "former_employee",
  prompt: "Have you ever worked for a company you're applying to?",
  suggested: "No",
});
const NOTICE = makeSavedQuestion({
  id: "notice_period",
  prompt: "How much notice do you need to give before you can start?",
  kind: "text",
  options: [],
});
const SALARY = makeSavedQuestion({
  id: "salary_range",
  prompt: "What yearly salary range are you looking for?",
  kind: "salary_range",
  options: [],
});
const RELOCATE = makeSavedQuestion({
  id: "relocate",
  prompt: "Are you willing to relocate for a job?",
  status: "answered",
  answer: "No",
  can_ask_each_time: false,
});

/** Serves the questions and records each save, answering it the way the API does. */
function serve(questions: SavedQuestion[]) {
  const puts: { id: string; body: SavedAnswerIn }[] = [];
  server.use(
    mockApi.get("/api/answers/questions", () => makeSavedQuestions(questions)),
    mockApi.put("/api/answers/{question_id}", async ({ params, request }) => {
      const body = (await request.json()) as SavedAnswerIn;
      const id = String(params.question_id);
      puts.push({ id, body });
      const question = questions.find((q) => q.id === id)!;
      const status: SavedQuestion["status"] = body.ask_each_time
        ? "ask_each_time"
        : body.answer
          ? "answered"
          : "unanswered";
      return { ...question, answer: body.answer ?? null, status };
    }),
  );
  return puts;
}

function card(prompt: string) {
  return screen.getByRole("heading", { name: prompt }).closest<HTMLElement>("[data-slot=card]")!;
}

describe("AnswersView", () => {
  it("shows each question with its status and how many are left", async () => {
    serve([FORMER, NOTICE, RELOCATE]);
    renderWithProviders(<AnswersView />);

    expect(await screen.findByText(/2 of 3 still need an answer/)).toBeVisible();
    // The suggested answer is offered, not saved.
    expect(within(card(FORMER.prompt)).getByRole("radio", { name: "No" })).toBeChecked();
    expect(within(card(FORMER.prompt)).getByText("Not answered")).toBeVisible();
    expect(within(card(RELOCATE.prompt)).getByText("Answered")).toBeVisible();
    expect(
      within(card(RELOCATE.prompt)).queryByRole("button", { name: "Ask me each time" }),
    ).not.toBeInTheDocument();
  });

  it("saves an answer and counts it", async () => {
    const puts = serve([FORMER, NOTICE]);
    const { user } = renderWithProviders(<AnswersView />);

    const notice = await screen.findByRole("heading", { name: NOTICE.prompt });
    const box = within(card(NOTICE.prompt)).getByRole("textbox", { name: "Answer" });
    await user.type(box, "2 weeks");
    await user.click(within(card(NOTICE.prompt)).getByRole("button", { name: "Save" }));

    expect(await screen.findByText(/1 of 2 still need an answer/)).toBeVisible();
    expect(puts).toEqual([
      { id: "notice_period", body: { answer: "2 weeks", ask_each_time: false } },
    ]);
    expect(notice).toBeVisible();
    expect(within(card(NOTICE.prompt)).getByText("Answered")).toBeVisible();
  });

  it("saves a salary range as numbers", async () => {
    const puts = serve([SALARY]);
    const { user } = renderWithProviders(<AnswersView />);

    await user.type(await screen.findByRole("spinbutton", { name: "Lowest salary" }), "85000");
    const save = screen.getByRole("button", { name: "Save" });
    expect(save).toBeDisabled();
    await user.type(screen.getByRole("spinbutton", { name: "Highest salary" }), "99000");
    await user.click(save);

    await screen.findByText("Answered");
    expect(puts[0].body).toEqual({
      answer: { min: 85000, max: 99000, currency: "USD" },
      ask_each_time: false,
    });
  });

  it("keeps the currency a saved range was in", async () => {
    const puts = serve([
      { ...SALARY, status: "answered", answer: { min: 85000, max: 99000, currency: "CAD" } },
    ]);
    const { user } = renderWithProviders(<AnswersView />);

    const high = await screen.findByRole("spinbutton", { name: "Highest salary" });
    await user.clear(high);
    await user.type(high, "105000");
    await user.click(screen.getByRole("button", { name: "Save" }));

    await vi.waitFor(() => expect(puts).toHaveLength(1));
    expect(puts[0].body.answer).toEqual({ min: 85000, max: 105000, currency: "CAD" });
  });

  it("leaves a question to ask each time", async () => {
    const puts = serve([FORMER]);
    const { user } = renderWithProviders(<AnswersView />);

    await user.click(await screen.findByRole("button", { name: "Ask me each time" }));

    expect(await screen.findByText("Asked each time")).toBeVisible();
    expect(puts).toEqual([{ id: "former_employee", body: { answer: null, ask_each_time: true } }]);
  });

  it("skips to the next question without saving", async () => {
    const puts = serve([FORMER, NOTICE]);
    const { user } = renderWithProviders(<AnswersView />);

    await user.click(await screen.findByRole("button", { name: "Skip" }));

    expect(card(NOTICE.prompt)).toHaveFocus();
    expect(puts).toEqual([]);
  });

  it("asks for the setup step first when there's no profile yet", async () => {
    server.use(
      mockApi.get("/api/answers/questions", () =>
        HttpResponse.json({ detail: "no profile", code: "profile_missing" }, { status: 404 }),
      ),
    );
    renderWithProviders(<AnswersView />);

    expect(await screen.findByRole("link", { name: "A few questions" })).toHaveAttribute(
      "href",
      "/onboarding",
    );
  });

  it("lists the answers remembered from review and forgets one", async () => {
    const remembered = [
      { wording: "do you have a valid driver s license", answer: "Yes" },
      { wording: "are you at least 18 years of age", answer: "Yes" },
    ];
    const deleted: string[] = [];
    server.use(
      mockApi.get("/api/answers/questions", () =>
        makeSavedQuestions(
          [NOTICE],
          1,
          remembered.filter((r) => !deleted.includes(r.wording)),
        ),
      ),
      mockApi.delete("/api/answers/remembered", ({ request }) => {
        deleted.push(new URL(request.url).searchParams.get("wording")!);
        return new HttpResponse(null, { status: 204 });
      }),
    );
    const { user } = renderWithProviders(<AnswersView />);

    const section = await screen.findByRole("region", { name: "Remembered from review" });
    expect(within(section).getAllByRole("listitem")).toHaveLength(2);
    const license = within(section).getByText(remembered[0].wording).closest("li")!;
    expect(license).toHaveTextContent("Yes");
    await user.click(within(license).getByRole("button", { name: "Remove" }));

    await vi.waitFor(() => expect(deleted).toEqual([remembered[0].wording]));
    await vi.waitFor(() => expect(within(section).getAllByRole("listitem")).toHaveLength(1));
  });

  it("shows no remembered section before anything is remembered", async () => {
    serve([NOTICE]);
    renderWithProviders(<AnswersView />);

    await screen.findByRole("heading", { name: NOTICE.prompt });
    expect(screen.queryByRole("region", { name: "Remembered from review" })).toBeNull();
  });

  it("saves nothing in the demo", async () => {
    serve([NOTICE]);
    server.use(mockApi.get("/api/settings", () => makeAppSettings({ demo: true })));
    const { user } = renderWithProviders(<AnswersView />);

    expect(await screen.findByText("The demo can’t save answers.")).toBeVisible();
    await user.type(screen.getByRole("textbox", { name: "Answer" }), "2 weeks");
    expect(screen.getByRole("button", { name: "Save" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Ask me each time" })).toBeDisabled();
  });
});
