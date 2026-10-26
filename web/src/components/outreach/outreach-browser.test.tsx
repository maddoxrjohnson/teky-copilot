import { screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { ReviewDecision } from "@/lib/api/types";
import { makeOutreachDraft, makeReviewItem, makeThreadStatus, page } from "@/test/fixtures";

const NOW = "2026-10-21T14:20:00Z";
import { apiError, mockApi } from "@/test/msw";
import { memoryRouter } from "@/test/navigation";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { OutreachBrowser } from "./outreach-browser";

vi.mock("next/navigation", () => import("@/test/navigation").then((m) => m.nextNavigationMock));

describe("OutreachBrowser", () => {
  beforeEach(() => memoryRouter.reset("/outreach"));

  it("switches status tabs through the URL", async () => {
    const statuses: (string | null)[] = [];
    server.use(
      mockApi.get("/api/outreach-drafts", ({ request }) => {
        statuses.push(new URL(request.url).searchParams.get("status"));
        return page([]);
      }),
    );
    const { user } = renderWithProviders(<OutreachBrowser />);
    expect(await screen.findByText("No outreach is waiting on you.")).toBeInTheDocument();

    await user.click(screen.getByRole("tab", { name: "Sent" }));

    expect(memoryRouter.searchParams.get("status")).toBe("sent");
    await waitFor(() => expect(statuses).toEqual(["pending_review", "sent"]));
  });

  it("approves a draft through its review item", async () => {
    const draft = makeOutreachDraft({
      status: "pending_review",
      subject: "Referral for the platform role",
      body: "Hi Sam, ...",
    });
    const review = makeReviewItem({ kind: "outreach", subject_id: draft.id });
    let approved: { id: unknown; body: ReviewDecision | null } | undefined;
    server.use(
      mockApi.get("/api/outreach-drafts", () => page([draft])),
      mockApi.get("/api/review-items", ({ request }) => {
        const params = new URL(request.url).searchParams;
        return params.get("subject_id") === draft.id &&
          params.get("kind") === "outreach" &&
          params.get("status") === "pending"
          ? page([review])
          : page([]);
      }),
      mockApi.post("/api/review-items/{item_id}/approve", async ({ params, request }) => {
        approved = { id: params.item_id, body: (await request.json()) as ReviewDecision | null };
        return makeReviewItem({ ...review, status: "approved" });
      }),
    );
    const { user } = renderWithProviders(<OutreachBrowser />);

    await user.click(await screen.findByRole("button", { name: "Referral for the platform role" }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("Hi Sam, ...");
    expect(dialog).toHaveTextContent("Email");
    expect(dialog).toHaveTextContent("Sam Rivera");
    expect(within(dialog).getByRole("link", { name: "sam@acme.example" })).toHaveAttribute(
      "href",
      "mailto:sam@acme.example",
    );

    expect(memoryRouter.searchParams.get("draft")).toBe(draft.id);

    await user.click(await screen.findByRole("button", { name: "Approve" }));
    const confirm = await screen.findByRole("dialog", { name: "Approve this outreach?" });
    expect(confirm).toHaveTextContent(
      "Teky will send “Referral for the platform role” from your Gmail to Sam Rivera, Recruiter at Acme (sam@acme.example).",
    );
    expect(approved).toBeUndefined();
    await user.click(within(confirm).getByRole("button", { name: "Approve" }));

    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(approved).toEqual({ id: review.id, body: null });
    expect(screen.queryByText(/No pending review item/)).not.toBeInTheDocument();
    expect(memoryRouter.searchParams.get("draft")).toBeNull();
    expect(screen.getByRole("tab", { name: "Pending review" })).toHaveFocus();
  });

  it("makes the reviewer acknowledge what the check flagged before approving", async () => {
    const draft = makeOutreachDraft({
      status: "pending_review",
      subject: "Platform role",
      body: "Hi Sam, at Google I built things.",
      violations: ["names not in the resume: Google"],
    });
    const review = makeReviewItem({ kind: "outreach", subject_id: draft.id });
    let approved: unknown;
    server.use(
      mockApi.get("/api/outreach-drafts", () => page([draft])),
      mockApi.get("/api/review-items", () => page([review])),
      mockApi.post("/api/review-items/{item_id}/approve", async ({ request }) => {
        approved = await request.json();
        return makeReviewItem({ ...review, status: "approved" });
      }),
    );
    const { user } = renderWithProviders(<OutreachBrowser />);

    await user.click(await screen.findByRole("button", { name: "Platform role" }));
    expect(await screen.findByRole("dialog")).toHaveTextContent("Sends to sam@acme.example");
    await user.click(await screen.findByRole("button", { name: "Approve" }));
    const confirm = await screen.findByRole("dialog", { name: "Approve this outreach?" });
    const send = within(confirm).getByRole("button", { name: "Approve" });
    expect(send).toBeDisabled();

    await user.click(within(confirm).getByRole("checkbox"));
    await user.click(send);

    await waitFor(() =>
      expect(approved).toEqual({ notes: null, acknowledge_warnings: true, submit_for_real: false }),
    );
  });

  it("needs a note to reject", async () => {
    const draft = makeOutreachDraft({ status: "pending_review", subject: "Quick question" });
    const review = makeReviewItem({ kind: "outreach", subject_id: draft.id });
    let rejected: unknown;
    server.use(
      mockApi.get("/api/outreach-drafts", () => page([draft])),
      mockApi.get("/api/review-items", () => page([review])),
      mockApi.post("/api/review-items/{item_id}/reject", async ({ request }) => {
        rejected = await request.json();
        return makeReviewItem({ ...review, status: "rejected" });
      }),
    );
    const { user } = renderWithProviders(<OutreachBrowser />);

    await user.click(await screen.findByRole("button", { name: "Quick question" }));
    await user.click(await screen.findByRole("button", { name: "Reject" }));
    const dialog = await screen.findByRole("dialog", { name: "Reject this draft?" });
    const submit = within(dialog).getByRole("button", { name: "Reject" });
    expect(submit).toBeDisabled();

    await user.type(within(dialog).getByLabelText("Why are you rejecting it?"), "Too pushy");
    await user.click(submit);
    await waitFor(() =>
      expect(rejected).toEqual({
        notes: "Too pushy",
        acknowledge_warnings: false,
        submit_for_real: false,
      }),
    );
  });

  it("opens the draft named in the URL and links to its application", async () => {
    const draft = makeOutreachDraft({
      status: "pending_review",
      subject: "Following up",
      application_id: "app-7",
    });
    memoryRouter.reset(`/outreach?draft=${draft.id}`);
    server.use(mockApi.get("/api/outreach-drafts", () => page([draft])));
    renderWithProviders(<OutreachBrowser />);

    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("Following up");
    expect(within(dialog).getByRole("link", { name: "View application" })).toHaveAttribute(
      "href",
      "/applications/app-7",
    );
  });

  it("fetches a linked draft that isn't on the current page", async () => {
    const draft = makeOutreachDraft({ status: "sent", subject: "Thanks for the chat" });
    memoryRouter.reset(`/outreach?draft=${draft.id}`);
    server.use(
      mockApi.get("/api/outreach-drafts", () => page([makeOutreachDraft()])),
      mockApi.get("/api/outreach-drafts/{draft_id}", ({ params }) =>
        params.draft_id === draft.id ? draft : apiError(404, "not_found", "Draft not found"),
      ),
    );
    renderWithProviders(<OutreachBrowser />);

    expect(await screen.findByRole("dialog")).toHaveTextContent("Thanks for the chat");
  });

  it("is read-only when no review item matches the draft", async () => {
    const draft = makeOutreachDraft({ status: "pending_review", subject: "Hello again" });
    server.use(mockApi.get("/api/outreach-drafts", () => page([draft])));
    const { user } = renderWithProviders(<OutreachBrowser />);

    await user.click(await screen.findByRole("button", { name: "Hello again" }));

    expect(await screen.findByText(/No pending review item was found/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Approve" })).not.toBeInTheDocument();
  });

  it("points an approved LinkedIn draft at the extension and counts it against the note limit", async () => {
    const draft = makeOutreachDraft({
      channel: "linkedin",
      status: "approved",
      subject: null,
      body: "Hi Sam, I applied to the platform role and would love to connect.",
    });
    memoryRouter.reset(`/outreach?status=approved&draft=${draft.id}`);
    server.use(mockApi.get("/api/outreach-drafts", () => page([draft])));
    renderWithProviders(<OutreachBrowser />);

    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByRole("note")).toHaveTextContent(
      "Use the Teky extension to insert this note",
    );
    expect(dialog).toHaveTextContent(`${draft.body.length}/300 characters`);
    expect(dialog).not.toHaveTextContent("too long for a connection note");
  });

  it("warns when a LinkedIn draft is too long for a connection note", async () => {
    const draft = makeOutreachDraft({
      channel: "linkedin",
      kind: "linkedin_connection_note",
      status: "pending_review",
      subject: null,
      body: "x".repeat(250),
    });
    memoryRouter.reset(`/outreach?draft=${draft.id}`);
    server.use(mockApi.get("/api/outreach-drafts", () => page([draft])));
    renderWithProviders(<OutreachBrowser />);

    const dialog = await screen.findByRole("dialog");
    // The preference (200 here) is what the backend check holds a note to, not LinkedIn's 300.
    await waitFor(() =>
      expect(dialog).toHaveTextContent("250/200 characters · too long for a connection note"),
    );
    // Not approved yet, so nothing to insert.
    expect(within(dialog).queryByRole("note")).not.toBeInTheDocument();
  });

  it("edits a pending draft, counting as you type, and shows what the check found", async () => {
    const draft = makeOutreachDraft({
      status: "pending_review",
      subject: "Platform role",
      body: "Hi Sam, at Google I built things.",
      violations: ["names not in the resume: Google"],
    });
    const patches: unknown[] = [];
    let current = draft;
    server.use(
      mockApi.get("/api/outreach-drafts", () => page([current])),
      mockApi.get("/api/outreach-drafts/{draft_id}/thread", () =>
        makeThreadStatus({ draft_id: draft.id, status: "pending_review", sent_at: null }),
      ),
      mockApi.patch("/api/outreach-drafts/{draft_id}", async ({ request }) => {
        const body = (await request.json()) as { body: string };
        patches.push(body);
        current = { ...draft, body: body.body, violations: [], updated_at: "2026-10-20T13:00:00Z" };
        return current;
      }),
    );
    memoryRouter.reset(`/outreach?draft=${draft.id}`);
    const { user } = renderWithProviders(<OutreachBrowser />);

    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByRole("list", { name: "Check results" })).toHaveTextContent(
      "names not in the resume: Google",
    );
    expect(within(dialog).getByLabelText("Subject")).toHaveValue("Platform role");
    const body = within(dialog).getByLabelText("Body");
    expect(dialog).toHaveTextContent("7/150 words");

    await user.clear(body);
    await user.type(body, "Hi Sam, at Cobalt Labs I built a rate limiter.");
    expect(dialog).toHaveTextContent("10/150 words · 46 characters");
    await user.click(within(dialog).getByRole("button", { name: "Save and recheck" }));

    expect(await screen.findByText("Draft saved")).toBeInTheDocument();
    expect(patches).toEqual([{ body: "Hi Sam, at Cobalt Labs I built a rate limiter." }]);
    await waitFor(() =>
      expect(within(dialog).queryByRole("list", { name: "Check results" })).not.toBeInTheDocument(),
    );
  });

  it("shows a sent email's thread and its follow-up", async () => {
    const draft = makeOutreachDraft({ status: "replied", sent_at: "2026-10-13T14:00:00Z" });
    const followUp = { id: "f0110000-0000-4000-8000-000000000001", status: "cancelled" } as const;
    server.use(
      mockApi.get("/api/outreach-drafts", () => page([draft])),
      mockApi.get("/api/outreach-drafts/{draft_id}/thread", () =>
        makeThreadStatus({
          draft_id: draft.id,
          status: "replied",
          sent_at: "2026-10-13T14:00:00Z",
          replied_at: "2026-10-15T16:30:00Z",
          follow_up: { ...followUp, scheduled_for: null, sent_at: null },
        }),
      ),
    );
    memoryRouter.reset(`/outreach?status=replied&draft=${draft.id}`);
    renderWithProviders(<OutreachBrowser />);

    const thread = await screen.findByRole("region", { name: "Thread" });
    expect(thread).toHaveTextContent("Sent Oct 13, 2026");
    expect(thread).toHaveTextContent("Replied Oct 15, 2026");
    expect(thread).toHaveTextContent("Follow-up drafted");
    expect(within(thread).getByText("Cancelled")).toBeInTheDocument();
    expect(within(thread).getByRole("link", { name: "Open" })).toHaveAttribute(
      "href",
      `/outreach?status=all&draft=${followUp.id}`,
    );
    // Sent, so the body is no longer editable.
    expect(screen.queryByLabelText("Body")).not.toBeInTheDocument();
  });

  it("warns when Gmail can't send an email that's waiting", async () => {
    const draft = makeOutreachDraft({ status: "scheduled", scheduled_for: NOW });
    server.use(
      mockApi.get("/api/outreach-drafts", () => page([draft])),
      mockApi.get("/api/outreach-drafts/{draft_id}/thread", () =>
        makeThreadStatus({
          draft_id: draft.id,
          status: "scheduled",
          sent_at: null,
          send_blocker: "the Gmail connection wasn't allowed to send mail",
        }),
      ),
    );
    memoryRouter.reset(`/outreach?status=scheduled&draft=${draft.id}`);
    renderWithProviders(<OutreachBrowser />);

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Can’t send yet: the Gmail connection wasn't allowed to send mail.",
    );
  });

  it("says when the contact's address has changed since the draft took it", async () => {
    const draft = makeOutreachDraft({
      status: "pending_review",
      to_email: "old@acme.example",
      recipient: { ...makeOutreachDraft().recipient, email: "new@acme.example" },
    });
    server.use(
      mockApi.get("/api/outreach-drafts", () => page([draft])),
      mockApi.get("/api/outreach-drafts/{draft_id}/thread", () =>
        makeThreadStatus({ draft_id: draft.id, status: "pending_review", sent_at: null }),
      ),
    );
    memoryRouter.reset(`/outreach?draft=${draft.id}`);
    renderWithProviders(<OutreachBrowser />);

    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent("Sends to old@acme.example");
    expect(dialog).toHaveTextContent(
      "The contact’s address is now new@acme.example. Save the draft to send there instead.",
    );
  });

  it("makes the reviewer accept an unverified address before approving, without starting on Approve", async () => {
    const base = makeOutreachDraft();
    const draft = makeOutreachDraft({
      status: "pending_review",
      subject: "Platform role",
      recipient: { ...base.recipient, email_status: "unverified" },
    });
    const review = makeReviewItem({ kind: "outreach", subject_id: draft.id });
    let approved: unknown;
    server.use(
      mockApi.get("/api/outreach-drafts", () => page([draft])),
      mockApi.get("/api/review-items", () => page([review])),
      mockApi.get("/api/outreach-drafts/{draft_id}/thread", () =>
        makeThreadStatus({ draft_id: draft.id, status: "pending_review", sent_at: null }),
      ),
      mockApi.post("/api/review-items/{item_id}/approve", async ({ request }) => {
        approved = await request.json();
        return makeReviewItem({ ...review, status: "approved" });
      }),
    );
    const { user } = renderWithProviders(<OutreachBrowser />);

    await user.click(await screen.findByRole("button", { name: "Platform role" }));
    await user.click(await screen.findByRole("button", { name: "Approve" }));
    const confirm = await screen.findByRole("dialog", { name: "Approve this outreach?" });
    const send = within(confirm).getByRole("button", { name: "Approve" });
    expect(send).toBeDisabled();

    // Focus lands on the first thing you can act on, the box, never on Approve.
    const box = within(confirm).getByRole("checkbox", {
      name: "The address is an unverified guess. Send to it anyway.",
    });
    expect(box).toHaveFocus();
    expect(send).not.toHaveFocus();
    await user.click(box);
    expect(send).toBeEnabled();
    await user.click(box);
    expect(send).toBeDisabled();
    await user.click(box);
    await user.click(send);

    await waitFor(() =>
      expect(approved).toEqual({ notes: null, acknowledge_warnings: true, submit_for_real: false }),
    );
  });
});
