import { configure, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import type { Profile, ProfileInput, ResumeImport } from "@/lib/api/types";
import {
  makeMasterResume,
  makeProfile,
  makeProfileDraft,
  makeResumeImport,
  makeSavedQuestions,
} from "@/test/fixtures";
import { queryKeys } from "@/lib/queries/keys";
import { apiError, mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { HEARD_PATTERN, ProfileStep } from "./profile-step";

configure({ asyncUtilTimeout: 3000 });

const otherAnswer = {
  patterns: ["Are you over 18?"],
  answer: "Yes",
  kind: "yes_no" as const,
  question: null,
  strict: false,
  field: null,
};

/** A saved profile with everything the form doesn't show filled in. */
const existing = makeProfile({
  work_authorization: {
    authorized_us: true,
    needs_sponsorship_now: false,
    needs_sponsorship_future: true,
    us_citizen: true,
    clearance: "secret",
  },
  education: {
    school: "State College",
    other_names: [],
    degree: "BS Business",
    major: "Finance",
    gpa: null,
    gpa_only_when_required: false,
    start: null,
    graduation: "2015-05-01",
  },
  work_history: [{ entry: "exp-acme", start: "2016-01-01", end: null }],
  languages: [{ name: "Spanish", fluent: true, native: false }],
  salary_expectation: { min: 90000, max: 110000, currency: "CAD" },
  answer_bank: [
    otherAnswer,
    {
      patterns: [HEARD_PATTERN],
      answer: "A friend at Acme",
      kind: "text",
      question: null,
      strict: false,
      field: null,
    },
  ],
});

const readyImport = makeResumeImport({
  status: "ready",
  master: makeMasterResume(),
  // Read from the PDF, but the profile mustn't copy it: the reviewed resume is where it comes from.
  profile: makeProfileDraft({
    education: {
      school: "State College",
      degree: "BS Business",
      major: null,
      gpa: null,
      start: null,
      graduation: null,
    },
  }),
});

function serve({ profile = null as Profile | null, imported = readyImport as ResumeImport } = {}) {
  const puts: ProfileInput[] = [];
  server.use(
    mockApi.get("/api/profile", () =>
      profile ? profile : apiError(404, "profile_missing", "no profile"),
    ),
    mockApi.get("/api/resume/import", () => imported),
    mockApi.put("/api/profile", async ({ request }) => {
      const body = (await request.json()) as ProfileInput;
      puts.push(body);
      return body as Profile;
    }),
  );
  return puts;
}

function renderStep() {
  const props = { onNext: vi.fn(), onBack: vi.fn() };
  return { ...renderWithProviders(<ProfileStep {...props} />), props };
}

function textbox(name: string) {
  return screen.getByRole("textbox", { name });
}

function question(name: string) {
  return within(screen.getByRole("group", { name }));
}

async function answerWorkQuestions(user: ReturnType<typeof renderStep>["user"]) {
  await user.click(
    question("Are you allowed to work in the US?").getByRole("radio", { name: "Yes" }),
  );
  await user.click(
    question("Do you need visa sponsorship to work in the US now?").getByRole("radio", {
      name: "No",
    }),
  );
  await user.click(
    question("Will you need visa sponsorship in the future?").getByRole("radio", { name: "No" }),
  );
  await user.click(question("Are you willing to relocate?").getByRole("radio", { name: "No" }));
}

describe("the profile questions", () => {
  it("starts from the saved profile over the resume draft", async () => {
    serve({ profile: existing });
    renderStep();

    expect(await screen.findByRole("textbox", { name: "Legal first name" })).toHaveValue("Morgan");
    expect(textbox("Legal last name")).toHaveValue("Ellis");
    expect(textbox("City")).toHaveValue("Springfield");
    expect(textbox("When a form asks how you heard about the job")).toHaveValue("A friend at Acme");
    expect(
      question("Will you need visa sponsorship in the future?").getByRole("radio", { name: "Yes" }),
    ).toBeChecked();
    expect(screen.getByRole("spinbutton", { name: "Lowest salary" })).toHaveValue(90000);
  });

  it("starts from the resume draft when nothing is saved", async () => {
    serve();
    renderStep();

    expect(await screen.findByRole("textbox", { name: "Legal first name" })).toHaveValue("Riley");
    expect(textbox("Email")).toHaveValue("riley.park@example.com");
    expect(textbox("City")).toHaveValue("Riverton");
    expect(textbox("Country")).toHaveValue("");
    expect(
      question("Are you allowed to work in the US?").queryByRole("radio", { checked: true }),
    ).not.toBeInTheDocument();
  });

  it("starts empty with no saved profile and no draft", async () => {
    serve({ imported: makeResumeImport() });
    renderStep();

    await screen.findByRole("textbox", { name: "Legal first name" });
    for (const box of screen.getAllByRole("textbox")) expect(box).toHaveValue("");
    expect(screen.getByLabelText("Earliest start date")).toHaveValue("");
  });

  it("asks every equal-opportunity question with decline as the default", async () => {
    serve();
    renderStep();

    await screen.findByRole("textbox", { name: "Legal first name" });
    for (const label of ["Gender", "Race", "Hispanic or Latino", "Veteran status", "Disability"]) {
      const select = screen.getByRole("combobox", { name: label });
      expect(select).toHaveValue("decline");
      expect(within(select).getByRole("option", { name: "Decline to answer" })).toBeInTheDocument();
    }
  });

  it("needs the work questions answered before saving", async () => {
    const puts = serve();
    const { user, props } = renderStep();

    await user.click(await screen.findByRole("button", { name: "Next" }));

    expect(screen.getAllByText("Choose yes or no.")).toHaveLength(4);
    expect(puts).toEqual([]);
    expect(props.onNext).not.toHaveBeenCalled();
  });

  it("saves a new profile from the draft, adding the how-you-heard answer", async () => {
    const puts = serve();
    const { user, props } = renderStep();

    await screen.findByRole("textbox", { name: "Legal first name" });
    await answerWorkQuestions(user);
    await user.selectOptions(
      screen.getByRole("combobox", { name: "Veteran status" }),
      "not_veteran",
    );
    await user.type(textbox("When a form asks how you heard about the job"), "Company website");
    await user.click(screen.getByRole("button", { name: "Next" }));

    await vi.waitFor(() => expect(props.onNext).toHaveBeenCalled());
    expect(puts).toEqual([
      {
        legal_name: { first: "Riley", middle: null, last: "Park" },
        preferred_name: null,
        email: "riley.park@example.com",
        phone: "555-0123",
        address: {
          street: null,
          city: "Riverton",
          state: "WY",
          zip: null,
          country: "United States",
        },
        links: { linkedin: null, github: null, portfolio: null },
        work_authorization: {
          authorized_us: true,
          needs_sponsorship_now: false,
          needs_sponsorship_future: false,
          us_citizen: null,
          clearance: null,
        },
        earliest_start: null,
        willing_to_relocate: false,
        salary_expectation: null,
        school_other_names: {},
        work_history: [],
        languages: [],
        ask_each_time: [],
        eeo: {
          gender: "decline",
          race: "decline",
          hispanic_latino: "decline",
          veteran: "not_veteran",
          disability: "decline",
        },
        answer_bank: [
          {
            patterns: [HEARD_PATTERN],
            answer: "Company website",
            kind: "text",
            question: "how_found",
            strict: false,
          },
        ],
      },
    ]);
    expect(puts[0]).not.toHaveProperty("education");
  });

  it("keeps what the form doesn't show and replaces only the how-you-heard answer", async () => {
    const puts = serve({ profile: existing });
    const { user, props } = renderStep();

    const heard = await screen.findByRole("textbox", {
      name: "When a form asks how you heard about the job",
    });
    await user.clear(heard);
    await user.type(heard, "Job board");
    await user.click(screen.getByRole("button", { name: "Next" }));

    await vi.waitFor(() => expect(props.onNext).toHaveBeenCalled());
    expect(puts).toEqual([
      {
        ...existing,
        answer_bank: [
          otherAnswer,
          {
            patterns: [HEARD_PATTERN],
            answer: "Job board",
            kind: "text",
            question: "how_found",
            strict: false,
            field: null,
          },
        ],
      },
    ]);
  });

  it("removes the how-you-heard answer when it is blanked", async () => {
    const puts = serve({ profile: existing });
    const { user, props } = renderStep();

    await user.clear(
      await screen.findByRole("textbox", { name: "When a form asks how you heard about the job" }),
    );
    await user.click(screen.getByRole("button", { name: "Next" }));

    await vi.waitFor(() => expect(props.onNext).toHaveBeenCalled());
    expect(puts[0].answer_bank).toEqual([otherAnswer]);
  });

  it("wants both salary numbers, lowest first", async () => {
    const puts = serve({ profile: existing });
    const { user } = renderStep();

    const low = await screen.findByRole("spinbutton", { name: "Lowest salary" });
    await user.clear(low);
    await user.type(low, "120000");
    await user.click(screen.getByRole("button", { name: "Next" }));
    expect(screen.getByText("The highest salary can’t be lower than the lowest.")).toBeVisible();

    await user.clear(screen.getByRole("spinbutton", { name: "Highest salary" }));
    await user.click(screen.getByRole("button", { name: "Next" }));
    expect(screen.getByText("Use a whole number, like 95000.")).toBeVisible();
    expect(puts).toEqual([]);
  });

  it("changes only the answer of a how-you-heard entry with extra patterns", async () => {
    const twoPatterns = {
      patterns: ["How did you hear about us?", "Referral source"],
      answer: "A friend",
      kind: "text" as const,
      question: null,
      strict: false,
      field: null,
    };
    const puts = serve({ profile: makeProfile({ answer_bank: [twoPatterns, otherAnswer] }) });
    const { user, props } = renderStep();

    const heard = await screen.findByRole("textbox", {
      name: "When a form asks how you heard about the job",
    });
    expect(heard).toHaveValue("A friend");
    await user.clear(heard);
    await user.type(heard, "Job board");
    await user.click(screen.getByRole("button", { name: "Next" }));

    await vi.waitFor(() => expect(props.onNext).toHaveBeenCalled());
    expect(puts[0].answer_bank).toEqual([
      { ...twoPatterns, answer: "Job board", question: "how_found" },
      otherAnswer,
    ]);
  });

  it("links to the answers page in a new tab and keeps what was saved there", async () => {
    const puts = serve({ profile: existing });
    const { user, props, queryClient } = renderStep();

    const link = await screen.findByRole("link", { name: "Answer those once in Your answers" });
    expect(link).toHaveAttribute("href", "/settings/answers");
    expect(link).toHaveAttribute("target", "_blank");

    const tagged = {
      patterns: ["Notice period"],
      answer: "2 weeks",
      kind: "text" as const,
      question: "notice_period",
      strict: false,
      field: null,
    };
    const heard = {
      patterns: ["How did you hear about us?"],
      answer: "Career fair",
      kind: "text" as const,
      question: "how_found",
      strict: false,
      field: null,
    };
    const meanwhile = {
      ...existing,
      salary_expectation: { min: 70000, max: 80000, currency: "USD" },
      earliest_start: "2027-03-01",
      willing_to_relocate: true,
      answer_bank: [otherAnswer, heard, tagged],
      ask_each_time: ["clearance"],
    };
    server.use(mockApi.get("/api/profile", () => meanwhile));
    await queryClient.refetchQueries({ queryKey: queryKeys.profile });
    await user.click(screen.getByRole("button", { name: "Next" }));

    await vi.waitFor(() => expect(props.onNext).toHaveBeenCalled());
    expect(puts[0]).toMatchObject({
      salary_expectation: meanwhile.salary_expectation,
      earliest_start: "2027-03-01",
      willing_to_relocate: true,
      answer_bank: meanwhile.answer_bank,
      ask_each_time: ["clearance"],
    });
  });

  it("has the answers page and banner count again after saving", async () => {
    serve({ profile: existing });
    const { user, props, queryClient } = renderStep();
    queryClient.setQueryData(queryKeys.answers, makeSavedQuestions());

    await user.click(await screen.findByRole("button", { name: "Next" }));

    await vi.waitFor(() => expect(props.onNext).toHaveBeenCalled());
    expect(queryClient.getQueryState(queryKeys.answers)?.isInvalidated).toBe(true);
  });

  it("takes what he changed in the form over what the answers page saved", async () => {
    const puts = serve({ profile: existing });
    const { user, props, queryClient } = renderStep();

    const low = await screen.findByRole("spinbutton", { name: "Lowest salary" });
    await user.clear(low);
    await user.type(low, "95000");
    server.use(
      mockApi.get("/api/profile", () => ({
        ...existing,
        salary_expectation: { min: 70000, max: 80000, currency: "USD" },
        earliest_start: "2027-03-01",
      })),
    );
    await queryClient.refetchQueries({ queryKey: queryKeys.profile });
    await user.click(screen.getByRole("button", { name: "Next" }));

    await vi.waitFor(() => expect(props.onNext).toHaveBeenCalled());
    expect(puts[0].salary_expectation).toEqual({ min: 95000, max: 110000, currency: "USD" });
    expect(puts[0].earliest_start).toBe("2027-03-01");
  });

  it("keeps the form and what he typed when a later refetch fails", async () => {
    serve({ profile: existing });
    const { user, queryClient } = renderStep();

    const city = await screen.findByRole("textbox", { name: "City" });
    await user.clear(city);
    await user.type(city, "Lakeside");
    server.use(mockApi.get("/api/profile", () => apiError(500, "internal_error", "boom")));
    await queryClient.refetchQueries({ queryKey: queryKeys.profile });
    await waitFor(() => expect(queryClient.getQueryState(queryKeys.profile)?.error).not.toBeNull());

    expect(screen.queryByText("Couldn’t load your answers.")).not.toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "City" })).toHaveValue("Lakeside");
  });

  it("says plainly that saving replaces a saved profile it can't read", async () => {
    serve({ imported: makeResumeImport() });
    server.use(
      mockApi.get("/api/profile", () =>
        apiError(500, "profile_invalid", "profile.yaml is invalid"),
      ),
    );
    renderStep();

    expect(await screen.findByRole("note")).toHaveTextContent(
      "Saving replaces your saved details with what you enter here.",
    );
    expect(screen.getByRole("textbox", { name: "Legal first name" })).toHaveValue("");
  });
});
