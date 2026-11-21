import { configure, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { MasterResume, RoleAnswer } from "@/lib/api/types";
import { makeAppSettings, makeMasterResume } from "@/test/fixtures";
import { apiError, mockApi } from "@/test/msw";
import { memoryRouter } from "@/test/navigation";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { resetProgressStore } from "./build-progress";
import { ResumeBuilder } from "./resume-builder";

vi.mock("next/navigation", () => import("@/test/navigation").then((m) => m.nextNavigationMock));

configure({ asyncUtilTimeout: 5000 });

const KEY = "teky.resume-build.v1";

const base = makeMasterResume();
const master = makeMasterResume({
  experience: [
    base.experience[0],
    {
      id: "exp-globex",
      org: "Globex",
      role: "Support Analyst",
      location: null,
      start: "Jan 2024",
      end: "Apr 2025",
      bullets: [{ id: "globex-tickets", text: "Closed support tickets", tags: [] }],
    },
  ],
  // Already taken, so new Acme bullets must skip it.
  extras: { Awards: [{ id: "exp-acme-1", text: "Intern of the month", tags: [] }] },
});

function serve({ current = master } = {}) {
  const sent = { questions: [] as RoleAnswer[][], bullets: [] as RoleAnswer[][] };
  const puts: MasterResume[] = [];
  server.use(
    mockApi.get("/api/resume/master", () => current),
    mockApi.put("/api/resume/master", async ({ request }) => {
      const body = (await request.json()) as MasterResume;
      puts.push(body);
      return body;
    }),
  );
  return { sent, puts };
}

function answerRounds(sent: RoleAnswer[][], rounds: string[][]) {
  server.use(
    mockApi.post("/api/resume/master/roles/{role_id}/questions", async ({ request }) => {
      const body = (await request.json()) as { answers: RoleAnswer[] };
      sent.push(body.answers);
      return { questions: rounds[sent.length - 1] ?? [] };
    }),
  );
}

function stored() {
  return JSON.parse(window.localStorage.getItem(KEY) ?? "null");
}

function seed(value: unknown) {
  window.localStorage.setItem(KEY, JSON.stringify(value));
}

const role = { answers: [], nothingMore: false, proposals: null, dropped: [] };

const answers = [
  { question: "What did you build?", answer: "A billing dashboard" },
  { question: "Who used it?", answer: "" },
];

beforeEach(() => {
  memoryRouter.reset("/resume/build");
  window.localStorage.clear();
  resetProgressStore();
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("ResumeBuilder", () => {
  it("leaves blank answers out and says when there's nothing more to ask", async () => {
    const { sent } = serve();
    answerRounds(sent.questions, [["What did you build?", "Who used it?", "How many users?"], []]);
    const { user } = renderWithProviders(<ResumeBuilder />);

    expect(await screen.findByText("Job 1 of 2")).toBeVisible();
    expect(screen.getByText("Cut p99 latency by 40%")).toBeVisible();
    await user.click(screen.getByRole("button", { name: "Get questions" }));

    await user.click(await screen.findByRole("textbox", { name: "What did you build?" }));
    await user.paste("  A billing dashboard ");
    await user.click(screen.getByRole("textbox", { name: "Who used it?" }));
    await user.paste("   ");
    await user.click(screen.getByRole("textbox", { name: "How many users?" }));
    await user.paste("About 40");
    await user.click(screen.getByRole("button", { name: "Ask follow-up questions" }));

    expect(await screen.findByText("Nothing more to ask, draft bullets now.")).toBeVisible();
    expect(sent.questions).toEqual([
      [],
      [
        { question: "What did you build?", answer: "A billing dashboard" },
        { question: "How many users?", answer: "About 40" },
      ],
    ]);
  }, 20_000);

  it("adds the kept and edited drafts with ids that don't clash", async () => {
    const { puts } = serve();
    let drafted: RoleAnswer[] | null = null;
    server.use(
      mockApi.post("/api/resume/master/roles/{role_id}/bullets", async ({ request, params }) => {
        expect(params.role_id).toBe("exp-acme");
        drafted = ((await request.json()) as { answers: RoleAnswer[] }).answers;
        return {
          bullets: ["Built a billing dashboard", "Helped finance", "Led the team"],
          dropped: [{ text: "Saved $1M a year", reason: "No answer mentions savings." }],
        };
      }),
    );
    seed({
      current: "exp-acme",
      roles: { "exp-acme": { answers, nothingMore: false, proposals: null, dropped: [] } },
    });
    const onAdded = vi.fn();
    const { user } = renderWithProviders(<ResumeBuilder onAdded={onAdded} />);

    await user.click(await screen.findByRole("button", { name: "Draft bullets" }));
    const first = within(await screen.findByRole("listitem", { name: "Draft 1" }));
    expect(drafted).toEqual([answers[0]]);

    const save = screen.getByRole("button", { name: "Add bullets to this job" });
    expect(save).toBeDisabled();
    await user.click(first.getByRole("button", { name: "Keep" }));
    const second = within(screen.getByRole("listitem", { name: "Draft 2" }));
    await user.click(second.getByRole("button", { name: "Edit" }));
    await user.clear(second.getByRole("textbox", { name: "Draft 2" }));
    await user.paste("  Helped finance close the books two days sooner ");
    await user.click(
      within(screen.getByRole("listitem", { name: "Draft 3" })).getByRole("button", {
        name: "Drop",
      }),
    );

    expect(screen.getByText(/Teky left out 1 draft because it couldn’t trace it/)).toBeVisible();
    expect(screen.getByText("Why: No answer mentions savings.")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Add 2 bullets to this job" }));

    expect(await screen.findByText("Job 2 of 2")).toBeVisible();
    expect(await screen.findByText("Added 2 bullets to Software Engineer Intern")).toBeVisible();
    expect(puts).toEqual([
      {
        ...master,
        experience: [
          {
            ...master.experience[0],
            bullets: [
              ...master.experience[0].bullets,
              { id: "exp-acme-2", text: "Built a billing dashboard", tags: [] },
              {
                id: "exp-acme-3",
                text: "Helped finance close the books two days sooner",
                tags: [],
              },
            ],
          },
          master.experience[1],
        ],
      },
    ]);
    await waitFor(() => expect(stored()).toEqual({ current: "exp-globex", roles: {} }));
    expect(onAdded).toHaveBeenCalledOnce();
  }, 20_000);

  it("explains when Teky's model isn't set up", async () => {
    serve();
    server.use(
      mockApi.post("/api/resume/master/roles/{role_id}/questions", () =>
        apiError(503, "llm_not_configured", "no model"),
      ),
    );
    const { user } = renderWithProviders(<ResumeBuilder />);

    await user.click(await screen.findByRole("button", { name: "Get questions" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(/Teky’s model isn’t set up yet/);
  });

  it("picks up where it left off and forgets jobs no longer on the resume", async () => {
    serve();
    seed({
      current: "exp-globex",
      roles: {
        "exp-globex": { answers, nothingMore: true, proposals: null, dropped: [] },
        "exp-gone": { answers, nothingMore: false, proposals: null, dropped: [] },
      },
    });
    renderWithProviders(<ResumeBuilder />);

    expect(await screen.findByText("Job 2 of 2")).toBeVisible();
    expect(screen.getByRole("heading", { name: "Support Analyst" })).toBeVisible();
    expect(screen.getByRole("textbox", { name: "What did you build?" })).toHaveValue(
      "A billing dashboard",
    );
    expect(screen.getByText("Nothing more to ask, draft bullets now.")).toBeVisible();
    await waitFor(() => expect(Object.keys(stored().roles)).toEqual(["exp-globex"]));
  });

  it("opens the job in the link, or the first one when it isn't known", async () => {
    serve();
    memoryRouter.reset("/resume/build?role=exp-globex");
    const { unmount } = renderWithProviders(<ResumeBuilder />);
    expect(await screen.findByText("Job 2 of 2")).toBeVisible();
    unmount();
    window.localStorage.clear();

    memoryRouter.reset("/resume/build?role=nope");
    renderWithProviders(<ResumeBuilder />);
    expect(await screen.findByText("Job 1 of 2")).toBeVisible();
  });

  it("still works when the browser won't store anything", async () => {
    const { sent } = serve();
    answerRounds(sent.questions, [["What did you build?"]]);
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    const { user } = renderWithProviders(<ResumeBuilder />);

    await user.click(await screen.findByRole("button", { name: "Get questions" }));
    expect(await screen.findByRole("textbox", { name: "What did you build?" })).toBeVisible();
  });

  it("adds nothing when the job was taken off the resume meanwhile", async () => {
    const { puts } = serve();
    seed({
      current: "exp-acme",
      roles: {
        "exp-acme": {
          answers,
          nothingMore: false,
          proposals: [{ text: "Built a billing dashboard", decision: "keep" }],
          dropped: [],
        },
      },
    });
    const { user } = renderWithProviders(<ResumeBuilder />);
    const save = await screen.findByRole("button", { name: "Add 1 bullet to this job" });

    serve({ current: { ...master, experience: [master.experience[1]] } });
    await user.click(save);

    expect(await screen.findByRole("alert")).toHaveTextContent(
      /This job isn’t on your resume any more, so nothing was added/,
    );
    expect(puts).toEqual([]);
  });

  it("doesn't send him off to the resume from inside setup", async () => {
    serve({ current: { ...master, experience: [] } });
    renderWithProviders(<ResumeBuilder roleInUrl={false} />);

    expect(await screen.findByText(/There are no jobs on your resume yet/)).toBeVisible();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });

  it("shows no building controls in the demo", async () => {
    serve();
    server.use(mockApi.get("/api/settings", () => makeAppSettings({ demo: true })));
    renderWithProviders(<ResumeBuilder />);

    expect(await screen.findByText(/This is the demo/)).toBeVisible();
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });

  it("points back to the resume when it has no jobs", async () => {
    serve({ current: makeMasterResume({ experience: [] }) });
    renderWithProviders(<ResumeBuilder />);

    expect(await screen.findByText(/There are no jobs on your resume yet/)).toBeVisible();
    expect(screen.getByRole("link", { name: "Back to your resume" })).toHaveAttribute(
      "href",
      "/resume",
    );
  });

  it("stops before the server's limits on answers", async () => {
    serve();
    const many = Array.from({ length: 21 }, (_, n) => ({ question: `Q${n}`, answer: "yes" }));
    seed({ current: "exp-acme", roles: { "exp-acme": { ...role, answers: many } } });
    const { unmount } = renderWithProviders(<ResumeBuilder />);

    expect(await screen.findByRole("alert")).toHaveTextContent(/up to 20 answers/);
    expect(screen.getByRole("button", { name: "Draft bullets" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Ask follow-up questions" })).toBeDisabled();
    unmount();

    const long = Array.from({ length: 6 }, (_, n) => ({
      question: `Q${n}`,
      answer: "a".repeat(1900),
    }));
    seed({ current: "exp-acme", roles: { "exp-acme": { ...role, answers: long } } });
    const second = renderWithProviders(<ResumeBuilder />);
    expect(await screen.findByRole("alert")).toHaveTextContent(/up to 10,000 at once/);
    expect(screen.getByRole("button", { name: "Draft bullets" })).toBeDisabled();
    second.unmount();

    seed({
      current: "exp-acme",
      roles: { "exp-acme": { ...role, answers: [{ question: "Q", answer: "a".repeat(2001) }] } },
    });
    renderWithProviders(<ResumeBuilder />);
    expect(await screen.findByRole("alert")).toHaveTextContent(/up to 2,000 characters/);
    const box = screen.getByRole("textbox", { name: "Q" });
    expect(box).toHaveAttribute("maxlength", "2000");
    expect(box).toHaveAccessibleDescription("2,001 of 2,000 characters");
    expect(screen.getByRole("button", { name: "Draft bullets" })).toBeDisabled();
  });

  it("says when drafting fails or the job is gone", async () => {
    serve();
    server.use(
      mockApi.post("/api/resume/master/roles/{role_id}/bullets", () =>
        apiError(503, "llm_unavailable", "busy"),
      ),
      mockApi.post("/api/resume/master/roles/{role_id}/questions", () =>
        apiError(404, "not_found", "no such role"),
      ),
    );
    seed({ current: "exp-acme", roles: { "exp-acme": { ...role, answers } } });
    const { user } = renderWithProviders(<ResumeBuilder />);

    await user.click(await screen.findByRole("button", { name: "Draft bullets" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Teky couldn’t get an answer just now. Try again in a minute.",
    );
    await user.click(screen.getByRole("button", { name: "Ask follow-up questions" }));
    expect(await screen.findByText(/This job isn’t on your saved resume any more/)).toBeVisible();
  });

  it("puts the job in the address as it moves", async () => {
    serve();
    const { user } = renderWithProviders(<ResumeBuilder />);

    await user.click(await screen.findByRole("button", { name: "Next job" }));
    expect(await screen.findByText("Job 2 of 2")).toBeVisible();
    expect(memoryRouter.searchParams.get("role")).toBe("exp-globex");
    await user.click(screen.getByRole("button", { name: "Previous job" }));
    expect(await screen.findByText("Job 1 of 2")).toBeVisible();
    expect(memoryRouter.searchParams.get("role")).toBe("exp-acme");
  });

  it("leaves the address alone when told to, as in the setup wizard", async () => {
    serve();
    memoryRouter.reset("/onboarding");
    const { user } = renderWithProviders(<ResumeBuilder roleInUrl={false} />);

    await user.click(await screen.findByRole("button", { name: "Next job" }));
    expect(await screen.findByText("Job 2 of 2")).toBeVisible();
    expect(memoryRouter.pathname).toBe("/onboarding");
    expect(memoryRouter.searchParams.get("role")).toBeNull();
  });

  it("builds the save from the server's latest resume", async () => {
    serve();
    seed({
      current: "exp-acme",
      roles: {
        "exp-acme": {
          ...role,
          answers,
          proposals: [{ text: "Built a dashboard", decision: "keep" }],
        },
      },
    });
    const { user } = renderWithProviders(<ResumeBuilder />);
    const save = await screen.findByRole("button", { name: "Add 1 bullet to this job" });

    const added = { id: "exp-acme-4", text: "Wrote the runbook", tags: [] };
    const newer = {
      ...master,
      experience: [
        { ...master.experience[0], bullets: [...master.experience[0].bullets, added] },
        master.experience[1],
      ],
    };
    const { puts } = serve({ current: newer });
    await user.click(save);

    await vi.waitFor(() => expect(puts).toHaveLength(1));
    expect(puts[0].experience[0].bullets).toEqual([
      ...newer.experience[0].bullets,
      { id: "exp-acme-5", text: "Built a dashboard", tags: [] },
    ]);
  });

  it("keeps drafts that arrive after the page was left", async () => {
    serve();
    let reply: () => void = () => {};
    server.use(
      mockApi.post("/api/resume/master/roles/{role_id}/bullets", async () => {
        await new Promise<void>((resolve) => (reply = resolve));
        return { bullets: ["Built a billing dashboard"], dropped: [] };
      }),
    );
    seed({ current: "exp-acme", roles: { "exp-acme": { ...role, answers } } });
    const { user, unmount } = renderWithProviders(<ResumeBuilder />);

    await user.click(await screen.findByRole("button", { name: "Draft bullets" }));
    expect(await screen.findByText(/This can take up to a minute/)).toBeVisible();
    unmount();
    reply();

    await vi.waitFor(() =>
      expect(stored().roles["exp-acme"].proposals).toEqual([
        { text: "Built a billing dashboard", decision: "undecided" },
      ]),
    );
  });

  it("keeps decided drafts when drafting again", async () => {
    serve();
    server.use(
      mockApi.post("/api/resume/master/roles/{role_id}/bullets", () => ({
        bullets: ["Kept one", "New one"],
        dropped: [],
      })),
    );
    seed({
      current: "exp-acme",
      roles: {
        "exp-acme": {
          ...role,
          answers,
          proposals: [
            { text: "Kept one", decision: "keep" },
            { text: "Dropped one", decision: "drop" },
            { text: "Undecided one", decision: "undecided" },
            // Already on the job, so it's forgotten on load.
            { text: "Cut p99 latency by 40%", decision: "keep" },
          ],
        },
      },
    });
    const { user } = renderWithProviders(<ResumeBuilder />);

    expect(await screen.findAllByRole("listitem", { name: /^Draft / })).toHaveLength(3);
    await user.click(screen.getByRole("button", { name: "Draft again" }));

    await waitFor(() => expect(screen.getByText("New one")).toBeVisible());
    const drafts = screen.getAllByRole("listitem", { name: /^Draft / });
    expect(drafts.map((item) => item.querySelector("p")?.textContent)).toEqual([
      "Kept one",
      "Dropped one",
      "New one",
    ]);
    expect(within(drafts[0]).getByRole("button", { name: "Keep" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });
});
