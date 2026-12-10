import { screen, waitFor, within } from "@testing-library/react";
import { HttpResponse } from "msw";
import { describe, expect, it } from "vitest";

import type { OpenField, OpenGroup, OpenQuestions, Propagated } from "@/lib/api/types";
import { makeAppSettings } from "@/test/fixtures";
import { mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { QuestionsView } from "./questions-view";

const ACME = "00000000-0000-4000-8000-000000000001";
const GLOBEX = "00000000-0000-4000-8000-000000000002";
const INITECH = "00000000-0000-4000-8000-000000000003";

function member(overrides: Partial<OpenField> = {}): OpenField {
  return {
    application_id: ACME,
    company: "Acme",
    job_title: "Backend Engineer",
    field_key: "#q",
    label: "Are you willing to travel?",
    answer: null,
    source: null,
    wording: "are you willing to travel",
    ...overrides,
  };
}

const TRAVEL: OpenGroup = {
  id: "travel",
  label: "Are you willing to travel?",
  kind: "radio",
  options: ["Yes", "No"],
  fields: [
    member(),
    member({
      application_id: GLOBEX,
      company: "Globex",
      job_title: "Platform Engineer",
      label: "Would you be open to traveling for work?",
      wording: "would you be open to traveling for work",
      answer: "No",
      source: "llm",
    }),
  ],
};

const LANGUAGES: OpenGroup = {
  id: "languages",
  label: "Which languages do you know?",
  kind: "checkbox",
  options: ["Python", "Go", "Rust"],
  fields: [member({ application_id: INITECH, company: "Initech", field_key: "#langs" })],
};

const NOTICE: OpenGroup = {
  id: "notice",
  label: "How much notice do you need?",
  kind: "text",
  options: [],
  fields: [member({ field_key: "#notice", label: "How much notice do you need?" })],
};

function serve(open: OpenQuestions, answered: Propagated = { filled: [], skipped: [] }) {
  const answers: { group: string; value: unknown }[] = [];
  const splits: { group: string; body: unknown }[] = [];
  let current = open;
  server.use(
    mockApi.get("/api/settings", () => makeAppSettings()),
    mockApi.get("/api/questions/open", () => current),
    mockApi.post("/api/questions/{group}/answer", async ({ params, request }) => {
      const body = (await request.json()) as { value: unknown };
      answers.push({ group: String(params.group), value: body.value });
      return answered;
    }),
    mockApi.post("/api/questions/{group}/split", async ({ params, request }) => {
      splits.push({ group: String(params.group), body: await request.json() });
      current = {
        ...current,
        groups: [
          { ...TRAVEL, fields: [TRAVEL.fields[0]!] },
          { ...TRAVEL, id: "travel-split", fields: [TRAVEL.fields[1]!] },
        ],
      };
      return new HttpResponse(null, { status: 204 });
    }),
  );
  return { answers, splits };
}

async function card(label: string) {
  const heading = await screen.findByRole("heading", { name: label });
  return heading.closest<HTMLElement>("[data-slot=card]")!;
}

describe("QuestionsView", () => {
  it("shows each group with the applications asking it and their answers", async () => {
    serve({ groups: [TRAVEL, NOTICE], barred: [] });
    renderWithProviders(<QuestionsView />);

    const travel = await card(TRAVEL.label);
    expect(travel).toHaveTextContent("Asked on 2 applications");
    expect(within(travel).getByRole("link", { name: "Acme, Backend Engineer" })).toHaveAttribute(
      "href",
      `/applications/${ACME}`,
    );
    expect(within(travel).getByRole("link", { name: "Globex, Platform Engineer" })).toHaveAttribute(
      "href",
      `/applications/${GLOBEX}`,
    );
    expect(travel).toHaveTextContent("Would you be open to traveling for work?");
    expect(travel).toHaveTextContent("Now: No");
    expect(
      within(travel)
        .getAllByRole("radio")
        .map((r) => r.getAttribute("value")),
    ).toEqual(["Yes", "No"]);
    expect(
      within(await card(NOTICE.label)).getByRole("textbox", { name: NOTICE.label }),
    ).toBeVisible();
    // One member alone has nothing to be split from.
    expect(
      within(await card(NOTICE.label)).queryByRole("button", { name: /Not the same question/ }),
    ).not.toBeInTheDocument();
  });

  it("answers a whole group and says where it went and where it didn't", async () => {
    const { answers } = serve(
      { groups: [TRAVEL], barred: [] },
      {
        filled: [{ application_id: ACME, company: "Acme", field_key: "#q" }],
        skipped: [
          { application_id: GLOBEX, company: "Globex", field_key: "#q", why: "options differ" },
        ],
      },
    );
    const { user } = renderWithProviders(<QuestionsView />);

    const travel = await card(TRAVEL.label);
    const answerAll = within(travel).getByRole("button", { name: "Answer all" });
    expect(answerAll).toBeDisabled();
    await user.click(within(travel).getByRole("radio", { name: "Yes" }));
    await user.click(answerAll);

    await waitFor(() => expect(answers).toEqual([{ group: "travel", value: "Yes" }]));
    const result = await screen.findByRole("status", { name: "Answer result" });
    expect(result).toHaveTextContent("Answered on 1 application");
    expect(within(result).getByRole("link", { name: "Acme" })).toHaveAttribute(
      "href",
      `/applications/${ACME}`,
    );
    expect(result).toHaveTextContent("Not answered on 1");
    expect(result).toHaveTextContent("Globex: options differ");
  });

  it("sends every box ticked on a question that takes several", async () => {
    const { answers } = serve({ groups: [LANGUAGES], barred: [] });
    const { user } = renderWithProviders(<QuestionsView />);

    const langs = await card(LANGUAGES.label);
    await user.click(within(langs).getByRole("checkbox", { name: "Python" }));
    await user.click(within(langs).getByRole("checkbox", { name: "Rust" }));
    await user.click(within(langs).getByRole("button", { name: "Answer all" }));

    await waitFor(() =>
      expect(answers).toEqual([{ group: "languages", value: ["Python", "Rust"] }]),
    );
  });

  it("splits one that isn't the same question and shows the groups again", async () => {
    const { splits } = serve({ groups: [TRAVEL], barred: [] });
    const { user } = renderWithProviders(<QuestionsView />);

    const travel = await card(TRAVEL.label);
    const globex = within(travel)
      .getByRole("link", { name: "Globex, Platform Engineer" })
      .closest("li")!;
    await user.click(
      within(globex).getByRole("button", {
        name: "Not the same question: Globex, Platform Engineer",
      }),
    );

    await waitFor(() =>
      expect(splits).toEqual([
        { group: "travel", body: { application_id: GLOBEX, field_key: "#q" } },
      ]),
    );
    await waitFor(() =>
      expect(screen.getAllByRole("heading", { name: TRAVEL.label })).toHaveLength(2),
    );
  });

  it("offers a split only where it separates something, and says who moves along", async () => {
    const again = { wording: "would you be open to traveling for work" };
    serve({
      groups: [
        {
          ...TRAVEL,
          fields: [
            member({ ...again }),
            member({ ...again, application_id: GLOBEX, company: "Globex" }),
            member({ application_id: INITECH, company: "Initech" }),
          ],
        },
        {
          ...TRAVEL,
          id: "same-words",
          label: "Can you travel?",
          fields: [member(), member({ application_id: GLOBEX, company: "Globex" })],
        },
      ],
      barred: [],
    });
    renderWithProviders(<QuestionsView />);

    const travel = await card(TRAVEL.label);
    const acme = within(travel)
      .getByRole("link", { name: "Acme, Backend Engineer" })
      .closest("li")!;
    expect(
      within(acme).getByRole("button", { name: "Not the same question: Acme, Backend Engineer" }),
    ).toBeVisible();
    expect(acme).toHaveTextContent("Moves with Globex");
    const initech = within(travel)
      .getByRole("link", { name: "Initech, Backend Engineer" })
      .closest("li")!;
    expect(initech).not.toHaveTextContent("Moves with");
    expect(
      within(await card("Can you travel?")).queryByRole("button", {
        name: /Not the same question/,
      }),
    ).not.toBeInTheDocument();
  });

  it("lists the ones that can't be shared, each with why and where to answer it", async () => {
    serve({
      groups: [TRAVEL],
      barred: [
        {
          ...member({ application_id: GLOBEX, company: "Globex", field_key: "#consent" }),
          label: "Do you consent to text messages?",
          reason: "consent is asked of you on each form",
        },
      ],
    });
    renderWithProviders(<QuestionsView />);

    const barred = await screen.findByRole("region", { name: "Answer these on their own form" });
    expect(barred).toHaveTextContent("Do you consent to text messages?");
    expect(barred).toHaveTextContent("consent is asked of you on each form");
    expect(within(barred).getByRole("link", { name: /Globex/ })).toHaveAttribute(
      "href",
      `/applications/${GLOBEX}`,
    );
  });

  it("says so when nothing is open", async () => {
    serve({ groups: [], barred: [] });
    renderWithProviders(<QuestionsView />);

    expect(await screen.findByText(/No questions are waiting on you/)).toBeVisible();
  });
});
