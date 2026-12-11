import { screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { AnswerEdit, Application, PreparedForm } from "@/lib/api/types";
import {
  makeAppSettings,
  makeApplication,
  makeFormAnswer,
  makeFormField,
  makePreparedForm,
} from "@/test/fixtures";
import { apiError, mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { FormPanel } from "./form-panel";

function seed({
  application = {},
  form = {},
  dryRun = true,
}: {
  application?: Partial<Application>;
  form?: Partial<PreparedForm> | null;
  dryRun?: boolean;
} = {}) {
  const app = makeApplication({ status: "needs_human", ...application });
  const prepared = form === null ? null : makePreparedForm({ application_id: app.id, ...form });
  const patches: AnswerEdit[][] = [];
  server.use(
    mockApi.get("/api/settings", () => makeAppSettings({ apply_dry_run: dryRun })),
    mockApi.get("/api/applications/{application_id}/prepared", () =>
      prepared ? prepared : apiError(404, "not_found", "PreparedForm not found"),
    ),
  );
  return { app, prepared: prepared!, patches };
}

const REMEMBER = "Use this answer for this question on every job";

function row(label: string) {
  return screen.getByText(label, { selector: "span" }).closest("tr")!;
}

describe("FormPanel", () => {
  it("shows the answers with their source, confidence and why", async () => {
    const { app } = seed();
    renderWithProviders(<FormPanel application={app} />);

    await screen.findByText("First Name");
    const name = row("First Name");
    expect(name).not.toHaveAttribute("data-flagged");
    expect(within(name).getByText("Jordan")).toBeInTheDocument();
    expect(within(name).getByText("Profile")).toBeInTheDocument();
    expect(within(name).getByRole("meter", { name: "Confidence" })).toHaveAttribute(
      "aria-valuenow",
      "98",
    );

    const why = row("Why Acme?");
    expect(why).toHaveAttribute("data-flagged");
    expect(within(why).getByText("Low confidence")).toBeInTheDocument();
    expect(within(why).getByText("AI draft")).toBeInTheDocument();
    expect(within(why).getByTitle("Drafted from the job description")).toBeInTheDocument();
    expect(within(why).getByRole("meter")).toHaveAttribute("aria-valuetext", "60%, low");
    // Flagged answers open for editing straight away.
    expect(within(why).getByRole("textbox", { name: "Why Acme?" })).toHaveValue("I like rockets.");

    const resume = row("Resume/CV");
    expect(resume).toHaveTextContent("Resume: resume.pdf");
    expect(within(resume).queryByRole("button", { name: /Edit/ })).not.toBeInTheDocument();

    expect(screen.getByRole("img", { name: /before submitting/ })).toHaveAttribute(
      "src",
      expect.stringContaining(`/api/applications/${app.id}/screenshots/prepared`),
    );
  });

  it("marks required questions in words for screen readers", async () => {
    const { app } = seed();
    renderWithProviders(<FormPanel application={app} />);

    await screen.findByText("First Name");
    const cell = within(row("First Name")).getAllByRole("cell")[0];
    expect(cell).toHaveTextContent("First Name * (required)");
    expect(within(cell).getByText("*")).toHaveAttribute("aria-hidden", "true");
    expect(within(cell).getByText("(required)")).toHaveClass("sr-only");
    expect(within(row("Why Acme?")).queryByText("(required)")).not.toBeInTheDocument();
  });

  it("shows the dry run and blockers banners", async () => {
    const { app } = seed();
    renderWithProviders(<FormPanel application={app} />);

    expect(await screen.findByRole("note")).toHaveTextContent(
      "Dry run is on. Approving fills in and checks the form, then stops before the submit button. Nothing is sent to Acme.",
    );
    const blockers = await screen.findByRole("region", { name: "Blockers" });
    expect(blockers).toHaveTextContent("Teky stopped before submitting: 1 blocker");
    expect(blockers).toHaveTextContent(
      "Will you require visa sponsorship?: profile.yaml doesn't say",
    );
    expect(blockers).toHaveTextContent("Still unanswered: Will you require visa sponsorship?");
  });

  it("leaves the dry run banner out when submits are real", async () => {
    const { app } = seed({ dryRun: false, form: { blockers: [], missing_required: [] } });
    renderWithProviders(<FormPanel application={app} />);

    await screen.findByText("First Name");
    expect(screen.queryByRole("note")).not.toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Blockers" })).not.toBeInTheDocument();
  });

  it("edits an unanswered choice with the field's own options", async () => {
    const { app, prepared, patches } = seed();
    let stored: PreparedForm | undefined;
    server.use(
      mockApi.get("/api/applications/{application_id}/prepared", () => stored ?? prepared),
      mockApi.patch("/api/applications/{application_id}/answers", async ({ request }) => {
        const body = (await request.json()) as { answers: AnswerEdit[] };
        patches.push(body.answers);
        stored = {
          ...prepared,
          edited_at: "2026-10-20T12:05:00Z",
          answers: [
            ...prepared.answers,
            makeFormAnswer({
              field_key: "#sponsorship",
              value: "No",
              source: "human",
              confidence: 1,
              rationale: "set by a person in review",
            }),
          ],
          unanswered: [],
          missing_required: [],
        };
        return stored;
      }),
    );
    const { user } = renderWithProviders(<FormPanel application={app} />);

    await screen.findByText("First Name");
    const sponsorship = row("Will you require visa sponsorship?");
    expect(sponsorship).toHaveAttribute("data-flagged");
    expect(sponsorship).toHaveTextContent("Required: profile.yaml doesn't say");
    const select = within(sponsorship).getByRole("combobox", {
      name: "Will you require visa sponsorship?",
    });
    expect(
      within(select)
        .getAllByRole("option")
        .map((o) => o.textContent),
    ).toEqual(["Choose…", "Yes", "No"]);

    await user.selectOptions(select, "No");
    await user.click(within(sponsorship).getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(patches).toEqual([
        [{ field_key: "#sponsorship", value: "No", remember: false, save_to_records: false }],
      ]),
    );
    expect(await screen.findByText("Answer saved")).toBeInTheDocument();
    const saved = row("Will you require visa sponsorship?");
    await waitFor(() => expect(saved).not.toHaveAttribute("data-flagged"));
    expect(within(saved).getByText("You")).toBeInTheDocument();
    expect(within(saved).queryByRole("combobox")).not.toBeInTheDocument();
    const blockers = screen.getByRole("region", { name: "Blockers" });
    expect(blockers).toHaveTextContent("Every blocker has been answered");
    expect(within(blockers).getByText("(answered)", { exact: false })).toBeInTheDocument();
  });

  it("says why the form is still stuck once every blocker has an answer", async () => {
    const answered = {
      answers: [
        makeFormAnswer({ field_key: "#sponsorship", value: "No", source: "human", confidence: 1 }),
      ],
      unanswered: [],
      missing_required: [],
    };
    const reason = "Save my answers: a new field since the form was prepared";
    const stuck = seed({ application: { failure_reason: reason }, form: answered });
    const { unmount } = renderWithProviders(<FormPanel application={stuck.app} />);

    const blockers = await screen.findByRole("region", { name: "Blockers" });
    expect(blockers).toHaveTextContent(
      `Every blocker has been answered, but Teky still stopped: ${reason}`,
    );
    unmount();

    const fine = seed({ form: answered });
    renderWithProviders(<FormPanel application={fine.app} />);
    expect(await screen.findByRole("region", { name: "Blockers" })).toHaveTextContent(
      /^Every blocker has been answered/,
    );
    expect(screen.getByRole("region", { name: "Blockers" })).not.toHaveTextContent("still stopped");
  });

  it("names the saved answer a reworded question took, but leaves its blocker open", async () => {
    const reused = makeFormAnswer({
      field_key: "#sponsorship",
      value: "No",
      source: "answer_bank",
      confidence: 0.8,
      rationale: "means the same as your saved answer for 'do you need visa sponsorship'",
      reused: {
        wording: "do you need visa sponsorship",
        how: "meaning",
        from_application: null,
        company: null,
      },
    });
    const { app } = seed({ form: { answers: [reused], unanswered: [], missing_required: [] } });
    renderWithProviders(<FormPanel application={app} />);

    await screen.findByText("Will you require visa sponsorship?");
    expect(row("Will you require visa sponsorship?")).toHaveTextContent(
      "From your saved answer: 'do you need visa sponsorship'",
    );
    // Reused in the same prepare that raised the blocker, so the blocker still stands.
    const blockers = screen.getByRole("region", { name: "Blockers" });
    expect(blockers).not.toHaveTextContent("Every blocker has been answered");
    expect(within(blockers).queryByText("(answered)", { exact: false })).not.toBeInTheDocument();
  });

  it.each([
    ["Globex", "Copied from your answer on Globex's application"],
    [null, "Copied from your answer to 'Are you willing to travel?'"],
  ])("says where a copied answer came from (company %s)", async (company, shown) => {
    const copied = makeFormAnswer({
      field_key: "#sponsorship",
      value: "No",
      source: "human",
      confidence: 1,
      reused: {
        wording: "Are you willing to travel?",
        how: "copied",
        from_application: company ? "00000000-0000-4000-8000-000000000001" : null,
        company,
      },
    });
    const { app } = seed({ form: { answers: [copied], unanswered: [], missing_required: [] } });
    renderWithProviders(<FormPanel application={app} />);

    await screen.findByText("Will you require visa sponsorship?");
    const shownRow = row("Will you require visa sponsorship?");
    expect(shownRow).toHaveTextContent(shown);
    expect(shownRow).not.toHaveTextContent("From your saved");
  });

  it("names no saved answer for one that wasn't reworded", async () => {
    const banked = makeFormAnswer({
      field_key: "#sponsorship",
      value: "No",
      source: "answer_bank",
      confidence: 0.8,
    });
    const { app } = seed({ form: { answers: [banked], unanswered: [], missing_required: [] } });
    renderWithProviders(<FormPanel application={app} />);

    await screen.findByText("Will you require visa sponsorship?");
    expect(row("Will you require visa sponsorship?")).not.toHaveTextContent("From your saved");
  });

  it("doesn't call the blockers just answered, or the dry run, a reason it's still stuck", async () => {
    const answered = {
      answers: [
        makeFormAnswer({ field_key: "#sponsorship", value: "No", source: "human", confidence: 1 }),
      ],
      unanswered: [],
      missing_required: [],
    };
    const summary = seed({ form: answered })
      .prepared.blockers.map((b) => b.detail)
      .join("; ");
    for (const reason of [summary, "dry run: ready to submit"]) {
      const { app } = seed({ application: { failure_reason: reason }, form: answered });
      const { unmount } = renderWithProviders(<FormPanel application={app} />);
      const blockers = await screen.findByRole("region", { name: "Blockers" });
      expect(blockers).toHaveTextContent(/^Every blocker has been answered/);
      expect(blockers).not.toHaveTextContent("still stopped");
      unmount();
    }
  });

  it("checks an answer before sending it and shows what the server refused", async () => {
    const { app, patches } = seed();
    server.use(
      mockApi.patch("/api/applications/{application_id}/answers", async ({ request }) => {
        patches.push(((await request.json()) as { answers: AnswerEdit[] }).answers);
        return apiError(422, "invalid_answer", "Why Acme?: too long for the form");
      }),
    );
    const { user } = renderWithProviders(<FormPanel application={app} />);

    await screen.findByText("First Name");
    const sponsorship = row("Will you require visa sponsorship?");
    await user.click(within(sponsorship).getByRole("button", { name: "Save" }));
    expect(within(sponsorship).getByRole("alert")).toHaveTextContent(
      "This question needs an answer.",
    );
    expect(within(sponsorship).getByRole("combobox")).toHaveAttribute("aria-invalid", "true");
    expect(patches).toEqual([]);

    const why = row("Why Acme?");
    const essay = within(why).getByRole("textbox", { name: "Why Acme?" });
    await user.clear(essay);
    await user.type(essay, "Because rockets.");
    await user.click(within(why).getByRole("button", { name: "Save" }));

    expect(await within(why).findByRole("alert")).toHaveTextContent(
      "Why Acme?: too long for the form",
    );
    expect(patches).toEqual([
      [{ field_key: "#why", value: "Because rockets.", remember: false, save_to_records: false }],
    ]);
  });

  it("offers to use an answer on every job only where it can be, and not on a sure one", async () => {
    const base = makePreparedForm();
    const { app } = seed({
      form: {
        fields: [
          ...base.fields.map((f) => ({
            ...f,
            rememberable: f.key !== "#why",
            remember_by_default: true,
          })),
          makeFormField({
            key: "#gender",
            label: "Gender",
            kind: "select",
            options: ["Male", "Female"],
          }),
        ],
      },
    });
    const { user } = renderWithProviders(<FormPanel application={app} />);

    await screen.findByText("First Name");
    const remember = { name: REMEMBER };
    expect(
      within(row("Will you require visa sponsorship?")).getByRole("checkbox", remember),
    ).toBeChecked();
    for (const label of ["Why Acme?", "Gender"]) {
      expect(within(row(label)).queryByRole("checkbox", remember)).not.toBeInTheDocument();
    }
    await user.click(screen.getByRole("button", { name: "Edit the answer to “First Name”" }));
    expect(within(row("First Name")).getByRole("textbox")).toBeInTheDocument();
    expect(within(row("First Name")).queryByRole("checkbox", remember)).not.toBeInTheDocument();
  });

  it("starts the tick unticked where a mistake would cost more than asking again", async () => {
    const base = makePreparedForm();
    const { app } = seed({
      form: { fields: base.fields.map((f) => ({ ...f, rememberable: true })) },
    });
    renderWithProviders(<FormPanel application={app} />);

    await screen.findByText("First Name");
    expect(
      within(row("Will you require visa sponsorship?")).getByRole("checkbox", { name: REMEMBER }),
    ).not.toBeChecked();
  });

  it("offers to correct an answer that came from a remembered one, unticked", async () => {
    const base = makePreparedForm();
    const { app } = seed({
      form: {
        fields: base.fields.map((f) => ({ ...f, rememberable: true, remember_by_default: true })),
        answers: [makeFormAnswer({ source: "answer_bank", confidence: 0.95 })],
      },
    });
    const { user } = renderWithProviders(<FormPanel application={app} />);

    await user.click(
      await screen.findByRole("button", { name: "Edit the answer to “First Name”" }),
    );
    // Saving it ticked would replace the saved answer every other form uses.
    expect(within(row("First Name")).getByRole("checkbox", { name: REMEMBER })).not.toBeChecked();
  });

  it("sends an answer to be used next time unless he unticks it", async () => {
    const base = makePreparedForm();
    const { app, prepared, patches } = seed({
      form: {
        fields: base.fields.map((f) => ({ ...f, rememberable: true, remember_by_default: true })),
      },
    });
    server.use(
      mockApi.patch("/api/applications/{application_id}/answers", async ({ request }) => {
        patches.push(((await request.json()) as { answers: AnswerEdit[] }).answers);
        return prepared;
      }),
    );
    const { user } = renderWithProviders(<FormPanel application={app} />);

    await screen.findByText("First Name");
    const sponsorship = row("Will you require visa sponsorship?");
    await user.selectOptions(within(sponsorship).getByRole("combobox"), "No");
    await user.click(within(sponsorship).getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(patches).toEqual([
        [{ field_key: "#sponsorship", value: "No", remember: true, save_to_records: false }],
      ]),
    );

    const why = row("Why Acme?");
    const essay = within(why).getByRole("textbox", { name: "Why Acme?" });
    await user.clear(essay);
    await user.type(essay, "Rockets.");
    await user.click(within(why).getByRole("checkbox", { name: REMEMBER }));
    await user.click(within(why).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(patches).toHaveLength(2));
    expect(patches[1]).toEqual([
      { field_key: "#why", value: "Rockets.", remember: false, save_to_records: false },
    ]);
  });

  it("unticks an answer that can't be kept for every job and says to save it again", async () => {
    const base = makePreparedForm();
    const { app, patches } = seed({
      form: {
        fields: base.fields.map((f) => ({ ...f, rememberable: true, remember_by_default: true })),
      },
    });
    server.use(
      mockApi.patch("/api/applications/{application_id}/answers", async ({ request }) => {
        patches.push(((await request.json()) as { answers: AnswerEdit[] }).answers);
        return apiError(
          422,
          "not_rememberable",
          "Why Acme?: the answer names Acme, so it can't be used for other jobs",
        );
      }),
    );
    const { user } = renderWithProviders(<FormPanel application={app} />);

    await screen.findByText("First Name");
    const why = row("Why Acme?");
    await user.click(within(why).getByRole("button", { name: "Save" }));

    expect(await within(why).findByRole("alert")).toHaveTextContent(
      "Save again to keep it for this job only.",
    );
    expect(within(why).getByRole("checkbox", { name: REMEMBER })).not.toBeChecked();
    expect(within(why).getByRole("textbox", { name: "Why Acme?" })).toHaveValue("I like rockets.");
  });

  it("offers to save a school's missing start date to his records instead of every job", async () => {
    const base = makePreparedForm();
    const month = makeFormField({
      key: "#start-month--0",
      label: "Start date month",
      kind: "select",
      options: ["July", "August"],
      rememberable: true,
      savable_to_records: true,
    });
    const { app, patches } = seed({
      form: {
        fields: [...base.fields.map((f) => ({ ...f, rememberable: true })), month],
        unanswered: [{ field_key: month.key, reason: "nothing on record for school 1" }],
      },
    });
    server.use(
      mockApi.patch("/api/applications/{application_id}/answers", async ({ request }) => {
        patches.push(((await request.json()) as { answers: AnswerEdit[] }).answers);
        return makePreparedForm({
          application_id: app.id,
          to_records: [{ field_key: month.key, saved: false, waiting_on: "year" }],
        });
      }),
    );
    const { user } = renderWithProviders(<FormPanel application={app} />);

    await screen.findByText("First Name");
    const records = { name: "Save to my records (forms only)" };
    const sponsorship = row("Will you require visa sponsorship?");
    expect(within(sponsorship).queryByRole("checkbox", records)).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Edit the answer to “Start date month”" }));
    const start = row("Start date month");
    expect(within(start).queryByRole("checkbox", { name: REMEMBER })).not.toBeInTheDocument();
    expect(within(start).getByText(/once its month and year are both answered/)).toBeVisible();
    await user.selectOptions(within(start).getByRole("combobox"), "August");
    await user.click(within(start).getByRole("checkbox", records));
    await user.click(within(start).getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(patches).toEqual([
        [{ field_key: month.key, value: "August", remember: false, save_to_records: true }],
      ]),
    );
    expect(
      await screen.findByText("Will save to your records once the start year is answered."),
    ).toBeInTheDocument();
  });

  it("opens a sure answer for editing on request", async () => {
    const { app, patches } = seed();
    server.use(
      mockApi.patch("/api/applications/{application_id}/answers", async ({ request }) => {
        patches.push(((await request.json()) as { answers: AnswerEdit[] }).answers);
        return makePreparedForm({ application_id: app.id });
      }),
    );
    const { user } = renderWithProviders(<FormPanel application={app} />);

    await user.click(
      await screen.findByRole("button", { name: "Edit the answer to “First Name”" }),
    );
    const name = within(row("First Name")).getByRole("textbox", { name: "First Name" });
    await user.clear(name);
    await user.type(name, "Jo");
    await user.click(within(row("First Name")).getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(patches).toEqual([
        [{ field_key: "#first_name", value: "Jo", remember: false, save_to_records: false }],
      ]),
    );
  });

  it("says which other applications an edit also answered, and which it didn't", async () => {
    const { app } = seed();
    server.use(
      mockApi.patch("/api/applications/{application_id}/answers", () =>
        makePreparedForm({
          application_id: app.id,
          propagated: {
            filled: [
              { application_id: "a1", company: "Globex", field_key: "#q" },
              { application_id: "a2", company: "Initech", field_key: "#q" },
            ],
            skipped: [
              { application_id: "a3", company: "Umbrella", field_key: "#q", why: "options differ" },
            ],
          },
        }),
      ),
    );
    const { user, rerender } = renderWithProviders(<FormPanel application={app} />);

    await screen.findByText("First Name");
    const sponsorship = row("Will you require visa sponsorship?");
    await user.selectOptions(within(sponsorship).getByRole("combobox"), "No");
    await user.click(within(sponsorship).getByRole("button", { name: "Save" }));

    const copied = await screen.findByRole("status", { name: "Copied answers" });
    expect(copied).toHaveTextContent("Also answered on 2 other applications");
    expect(copied).toHaveTextContent("Not copied to 1");
    expect(copied).toHaveTextContent("Umbrella: options differ");

    // Coming back to the page later, the note is gone.
    rerender(<FormPanel key="again" application={app} />);
    await screen.findByText("First Name");
    expect(screen.queryByRole("status", { name: "Copied answers" })).not.toBeInTheDocument();
  });

  it("says nothing about copies when an edit answered nowhere else", async () => {
    const { app } = seed();
    server.use(
      mockApi.patch("/api/applications/{application_id}/answers", () =>
        makePreparedForm({ application_id: app.id, propagated: { filled: [], skipped: [] } }),
      ),
    );
    const { user } = renderWithProviders(<FormPanel application={app} />);

    await screen.findByText("First Name");
    const sponsorship = row("Will you require visa sponsorship?");
    await user.selectOptions(within(sponsorship).getByRole("combobox"), "No");
    await user.click(within(sponsorship).getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(
        within(row("Will you require visa sponsorship?")).queryByRole("combobox"),
      ).not.toBeInTheDocument(),
    );
    expect(screen.queryByRole("status", { name: "Copied answers" })).not.toBeInTheDocument();
  });

  it("closes a flagged answer's editor without changing it", async () => {
    const { app, patches } = seed();
    const { user } = renderWithProviders(<FormPanel application={app} />);

    await screen.findByText("First Name");
    const why = row("Why Acme?");
    await user.click(within(why).getByRole("button", { name: "Cancel" }));

    expect(within(why).queryByRole("textbox")).not.toBeInTheDocument();
    expect(why).toHaveTextContent("I like rockets.");
    expect(why).toHaveAttribute("data-flagged");
    expect(patches).toEqual([]);
    await user.click(within(why).getByRole("button", { name: "Edit the answer to “Why Acme?”" }));
    expect(within(why).getByRole("textbox", { name: "Why Acme?" })).toHaveValue("I like rockets.");
  });

  it("gives a long answer in a one-line input room to read", async () => {
    const base = makePreparedForm();
    const long =
      "Runpod builds the infrastructure I keep reaching for, and I'd like to work on it full time.";
    const { app } = seed({
      form: {
        fields: base.fields.map((f) => (f.key === "#why" ? { ...f, kind: "text" } : f)),
        answers: base.answers.map((a) => (a.field_key === "#why" ? { ...a, value: long } : a)),
      },
    });
    renderWithProviders(<FormPanel application={app} />);

    await screen.findByText("First Name");
    const box = within(row("Why Acme?")).getByRole("textbox", { name: "Why Acme?" });
    expect(box.tagName).toBe("TEXTAREA");
    expect(box).toHaveValue(long);
  });

  it("locks answers once the application is approved", async () => {
    const { app } = seed({ application: { status: "approved" } });
    renderWithProviders(<FormPanel application={app} />);

    await screen.findByText("First Name");
    expect(screen.queryByRole("button", { name: /Edit the answer/ })).not.toBeInTheDocument();
    expect(screen.queryByRole("combobox")).not.toBeInTheDocument();
    expect(row("Why Acme?")).toHaveTextContent("I like rockets.");
    expect(
      screen.queryByRole("button", { name: "Fill in the form again" }),
    ).not.toBeInTheDocument();
  });

  it("offers to fill in a form that hasn't been prepared", async () => {
    const { app } = seed({ application: { status: "tailored" }, form: null });
    let prepared: string | undefined;
    server.use(
      mockApi.post(
        "/api/applications/{application_id}/prepare",
        ({ params }) => {
          prepared = String(params.application_id);
          return { application_id: prepared, queued: true };
        },
        202,
      ),
    );
    const { user } = renderWithProviders(<FormPanel application={app} />);

    expect(
      await screen.findByText("Teky hasn’t filled in the application form yet."),
    ).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Fill in the form" }));
    await waitFor(() => expect(prepared).toBe(app.id));
    expect(await screen.findByText("Filling in the form")).toBeInTheDocument();
  });

  it("fills in a form that stopped short again", async () => {
    const { app } = seed({ application: { status: "needs_human" } });
    let prepared: string | undefined;
    server.use(
      mockApi.post(
        "/api/applications/{application_id}/prepare",
        ({ params }) => {
          prepared = String(params.application_id);
          return { application_id: prepared, queued: true };
        },
        202,
      ),
    );
    const { user } = renderWithProviders(<FormPanel application={app} />);

    await screen.findByText("First Name");
    await user.click(screen.getByRole("button", { name: "Fill in the form again" }));
    await waitFor(() => expect(prepared).toBe(app.id));
  });

  it("shows a drafted cover letter's text and removes it", async () => {
    const letter = "I build freight software.\n\nI would like to join.";
    const base = makePreparedForm();
    const { app, patches } = seed({
      form: {
        fields: [
          ...base.fields,
          makeFormField({ key: "#cover", label: "Cover Letter", kind: "file" }),
        ],
        answers: [
          ...base.answers,
          makeFormAnswer({
            field_key: "#cover",
            value: {
              kind: "cover_letter",
              path: "/var/teky/Jordan Rivera Cover Letter.pdf",
              text: letter,
            },
            source: "llm",
            confidence: 0.6,
          }),
        ],
      },
    });
    server.use(
      mockApi.patch("/api/applications/{application_id}/answers", async ({ request }) => {
        patches.push(((await request.json()) as { answers: AnswerEdit[] }).answers);
        return makePreparedForm({ application_id: app.id });
      }),
    );
    const { user } = renderWithProviders(<FormPanel application={app} />);

    await screen.findByText("First Name");
    const cover = row("Cover Letter");
    expect(cover).toHaveTextContent("Jordan Rivera Cover Letter.pdf");
    expect(within(cover).getByText(/I build freight software\./)).toHaveClass(
      "whitespace-pre-wrap",
    );
    expect(within(cover).queryByRole("button", { name: /Edit/ })).not.toBeInTheDocument();

    await user.click(
      within(cover).getByRole("button", {
        name: "Remove the drafted cover letter for “Cover Letter”",
      }),
    );

    await waitFor(() =>
      expect(patches).toEqual([
        [{ field_key: "#cover", value: null, remember: false, save_to_records: false }],
      ]),
    );
    expect(
      within(row("Resume/CV")).queryByRole("button", { name: /Remove the drafted/ }),
    ).not.toBeInTheDocument();
  });
});
