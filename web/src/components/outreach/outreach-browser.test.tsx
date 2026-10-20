import { screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import type { ReviewDecision } from "@/lib/api/types";
import { makeOutreachDraft, makeReviewItem, page } from "@/test/fixtures";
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
      "Teky will send “Referral for the platform role” as an email to Sam Rivera, Recruiter at Acme (sam@acme.example).",
    );
    expect(approved).toBeUndefined();
    await user.click(within(confirm).getByRole("button", { name: "Approve" }));

    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(approved).toEqual({ id: review.id, body: null });
    expect(screen.queryByText(/No pending review item/)).not.toBeInTheDocument();
    expect(memoryRouter.searchParams.get("draft")).toBeNull();
    expect(screen.getByRole("tab", { name: "Pending review" })).toHaveFocus();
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
    await waitFor(() => expect(rejected).toEqual({ notes: "Too pushy" }));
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
      status: "pending_review",
      subject: null,
      body: "x".repeat(301),
    });
    memoryRouter.reset(`/outreach?draft=${draft.id}`);
    server.use(mockApi.get("/api/outreach-drafts", () => page([draft])));
    renderWithProviders(<OutreachBrowser />);

    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveTextContent(
      "301/300 characters (200 on a free LinkedIn account) · too long for a connection note",
    );
    // Not approved yet, so nothing to insert.
    expect(within(dialog).queryByRole("note")).not.toBeInTheDocument();
  });
});
