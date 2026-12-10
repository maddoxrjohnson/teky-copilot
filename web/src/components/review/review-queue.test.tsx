import { screen, waitFor, within } from "@testing-library/react";
import { delay } from "msw";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { makeApplicationSubject, makeOutreachSubject, makeReviewItem, page } from "@/test/fixtures";
import { apiError, mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { GoShortcuts } from "../shell/go-shortcuts";
import { ReviewQueue } from "./review-queue";

const navigation = vi.hoisted(() => ({ push: vi.fn() }));

vi.mock("next/navigation", () => ({
  usePathname: () => "/review",
  useRouter: () => ({ push: navigation.push }),
}));

/** Ids the fake server has resolved, so refetches after a decision leave them out. */
const decided = new Set<string>();

function applicationItem(title: string, created_at: string, overrides = {}) {
  return makeReviewItem({
    kind: "application",
    created_at,
    subject: makeApplicationSubject({ job_title: title, ...overrides }),
  });
}

/** Two applications, one outreach draft and one needs_human item. */
function seed({ untailored = false } = {}) {
  decided.clear();

  const older = applicationItem("Backend Engineer", "2026-10-18T09:00:00Z", {
    ...(untailored && { resume_version_id: null }),
  });
  const newer = applicationItem("Platform Engineer", "2026-10-19T09:00:00Z", {
    form: { prepared_at: "2026-10-19T09:05:00Z", blockers: 0, missing_required: 0, to_check: 0 },
  });
  const stuck = makeReviewItem({
    kind: "needs_human",
    reason: "Captcha on the application form",
    created_at: "2026-10-17T09:00:00Z",
    subject: makeApplicationSubject({
      job_title: "Data Engineer",
      status: "needs_human",
      form: { prepared_at: "2026-10-17T09:05:00Z", blockers: 2, missing_required: 1, to_check: 0 },
    }),
  });
  const outreach = makeReviewItem({
    kind: "outreach",
    created_at: "2026-10-16T09:00:00Z",
    subject: makeOutreachSubject({ subject: "Coffee chat?", contact_name: "Priya Natarajan" }),
  });

  // Out of order on purpose: the queue sorts by age itself.
  const items = [newer, outreach, stuck, older];
  server.use(mockApi.get("/api/review-items", () => page(items.filter((i) => !decided.has(i.id)))));
  return { older, newer, stuck, outreach, items };
}

function rows() {
  return screen.getAllByRole("article");
}

async function renderQueue() {
  const result = renderWithProviders(<ReviewQueue />);
  await screen.findByText("Backend Engineer");
  await screen.findByText("Platform Engineer");
  return result;
}

describe("ReviewQueue", () => {
  beforeEach(() => navigation.push.mockReset());

  it("groups pending items by kind, oldest first within each group", async () => {
    seed();
    await renderQueue();

    const headings = screen.getAllByRole("heading", { level: 2 }).map((h) => h.textContent);
    expect(headings).toEqual(["Applications", "Needs a human", "Outreach"]);

    const applications = screen.getByRole("region", { name: "Applications" });
    const titles = within(applications)
      .getAllByRole("article")
      .map((row) => within(row).getByText(/Engineer$/).textContent);
    expect(titles).toEqual(["Backend Engineer", "Platform Engineer"]);

    expect(screen.getByText("Coffee chat?")).toBeInTheDocument();
    expect(screen.getByText("To Priya Natarajan at Acme")).toBeInTheDocument();
    expect(screen.getByText("Captcha on the application form")).toBeInTheDocument();
  });

  it("lists an approved application whose submit hit a CAPTCHA under Captcha", async () => {
    decided.clear();
    const held = makeReviewItem({
      kind: "needs_human",
      reason: "A CAPTCHA came up on submit",
      created_at: "2026-10-17T09:00:00Z",
      subject: makeApplicationSubject({ job_title: "Data Engineer", status: "captcha" }),
    });
    const stuck = makeReviewItem({
      kind: "needs_human",
      reason: "Couldn't fill the start date",
      created_at: "2026-10-18T09:00:00Z",
      subject: makeApplicationSubject({ job_title: "ML Engineer", status: "needs_human" }),
    });
    server.use(mockApi.get("/api/review-items", () => page([stuck, held])));
    renderWithProviders(<ReviewQueue />);
    await screen.findByText("Data Engineer");

    const headings = screen.getAllByRole("heading", { level: 2 }).map((h) => h.textContent);
    expect(headings).toEqual(["Captcha", "Needs a human"]);
    const captcha = screen.getByRole("region", { name: "Captcha" });
    expect(within(captcha).getByText("Data Engineer")).toBeInTheDocument();
    expect(within(captcha).queryByText("ML Engineer")).not.toBeInTheDocument();
    expect(within(captcha).getByRole("article")).toHaveAccessibleName(/^Captcha review/);
  });

  it("shows whether each application's form is ready", async () => {
    seed();
    await renderQueue();

    const row = (title: string) => screen.getByText(title).closest("article")!;
    expect(within(row("Platform Engineer")).getByText("form ready")).toBeInTheDocument();
    expect(
      within(row("Data Engineer")).getByText("form: 2 blockers, 1 unanswered"),
    ).toBeInTheDocument();
    // Not prepared yet, so nothing to say about the form.
    expect(row("Backend Engineer")).not.toHaveTextContent(/form/);
  });

  it("moves with j/k and approves the selected item before the server answers", async () => {
    const { newer } = seed();
    let approved: string | undefined;
    server.use(
      mockApi.post("/api/review-items/{item_id}/approve", async ({ params }) => {
        approved = String(params.item_id);
        await delay(100);
        decided.add(approved);
        return makeReviewItem({ ...newer, status: "approved" });
      }),
    );
    const { user } = await renderQueue();

    await user.keyboard("j");
    expect(rows()[0]).toHaveFocus();
    await user.keyboard("jjk");
    expect(rows()[1]).toHaveFocus();

    await user.keyboard("a");
    await waitFor(() => expect(rows()).toHaveLength(3));
    expect(screen.queryByText("Platform Engineer")).not.toBeInTheDocument();
    expect(approved).toBe(newer.id);
    // The row that slid into place takes focus so the next keystroke acts on it.
    expect(rows()[1]).toHaveFocus();
    expect(await screen.findByText("Approved")).toBeInTheDocument();
  });

  it("puts the item back and explains when the server refuses", async () => {
    const { items } = seed();
    let loads = 0;
    server.use(
      mockApi.post("/api/review-items/{item_id}/approve", async () => {
        await delay(50);
        return apiError(409, "already_resolved", "Review item is already resolved");
      }),
      // Hold the post-error refetch back so only the rollback can restore the row.
      mockApi.get("/api/review-items", async () => {
        loads += 1;
        if (loads > 1) await new Promise(() => {});
        return page(items);
      }),
    );
    const { user } = await renderQueue();

    await user.click(within(rows()[0]).getByRole("button", { name: "Approve" }));
    await waitFor(() => expect(rows()).toHaveLength(3));

    expect(await screen.findByText("Could not approve item")).toBeInTheDocument();
    expect(screen.getByText("Review item is already resolved")).toBeInTheDocument();
    expect(rows()).toHaveLength(4);
    expect(screen.getByText("Backend Engineer")).toBeInTheDocument();
  });

  it("asks for a note before rejecting with r", async () => {
    const { older } = seed();
    let body: unknown;
    server.use(
      mockApi.post("/api/review-items/{item_id}/reject", async ({ request, params }) => {
        body = await request.json();
        decided.add(String(params.item_id));
        return makeReviewItem({ ...older, status: "rejected" });
      }),
    );
    const { user } = await renderQueue();

    await user.keyboard("jr");
    const dialog = await screen.findByRole("dialog", { name: "Reject this application?" });
    const submit = within(dialog).getByRole("button", { name: "Reject" });
    expect(submit).toBeDisabled();

    await user.type(within(dialog).getByLabelText("Why are you rejecting it?"), "   ");
    expect(submit).toBeDisabled();
    await user.type(
      within(dialog).getByLabelText("Why are you rejecting it?"),
      "Needs a clearance",
    );
    await user.click(submit);

    await waitFor(() =>
      expect(body).toEqual({
        notes: "Needs a clearance",
        acknowledge_warnings: false,
        submit_for_real: false,
      }),
    );
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    await waitFor(() => expect(screen.queryByText("Backend Engineer")).not.toBeInTheDocument());
    // Focus lands on the row that took its place, not on <body>.
    await waitFor(() => expect(rows()[0]).toHaveFocus());
    expect(rows()[0]).toHaveTextContent("Platform Engineer");
  });

  it("starts each rejection with an empty note", async () => {
    seed();
    const { user } = await renderQueue();

    await user.keyboard("jr");
    let dialog = await screen.findByRole("dialog");
    await user.type(within(dialog).getByLabelText("Why are you rejecting it?"), "Not a fit");
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(rows()[0]).toHaveFocus();

    await user.keyboard("jr");
    dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByLabelText("Why are you rejecting it?")).toHaveValue("");
  });

  it("only decides on the row that holds focus", async () => {
    seed();
    let approvals = 0;
    server.use(
      mockApi.post("/api/review-items/{item_id}/approve", ({ params }) => {
        approvals += 1;
        decided.add(String(params.item_id));
        return makeReviewItem({ id: String(params.item_id), status: "approved" });
      }),
    );
    const { user } = renderWithProviders(
      <>
        <button type="button">Elsewhere</button>
        <ReviewQueue />
      </>,
    );
    await screen.findByText("Backend Engineer");

    await user.click(screen.getByRole("button", { name: "Elsewhere" }));
    await user.keyboard("ar");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(approvals).toBe(0);

    // Holding the key down approves one item, not each one that slides into place.
    await user.keyboard("j{a>3/}");
    await waitFor(() => expect(rows()).toHaveLength(3));
    expect(approvals).toBe(1);
  });

  it("won't one-key approve a stuck item or one without a tailored resume", async () => {
    const { stuck } = seed({ untailored: true });
    let approvals = 0;
    server.use(
      mockApi.post("/api/review-items/{item_id}/approve", () => {
        approvals += 1;
        return makeReviewItem({ status: "approved" });
      }),
    );
    const { user } = await renderQueue();

    const first = rows()[0];
    expect(within(first).getByText("Needs a tailored resume before approval.")).toBeVisible();
    expect(within(first).getByRole("button", { name: "Approve" })).toBeDisabled();
    await user.keyboard("ja");
    // The row's note plus a toast explaining why nothing happened.
    await waitFor(() =>
      expect(screen.getAllByText("Needs a tailored resume before approval.")).toHaveLength(2),
    );

    const stuckRow = screen.getByRole("region", { name: "Needs a human" });
    expect(within(stuckRow).queryByRole("button", { name: "Approve" })).not.toBeInTheDocument();
    await user.keyboard("jja");
    expect(rows()[2]).toHaveFocus();
    expect(rows()[2]).toHaveTextContent("Captcha on the application form");
    expect(approvals).toBe(0);

    await user.keyboard("o");
    expect(navigation.push).toHaveBeenCalledWith(`/applications/${stuck.subject_id}`);
  });

  it("won't one-key approve a form with answers to check", async () => {
    decided.clear();
    const drafted = applicationItem("ML Engineer", "2026-10-19T09:00:00Z", {
      form: { prepared_at: "2026-10-19T09:05:00Z", blockers: 0, missing_required: 0, to_check: 2 },
    });
    let approvals = 0;
    server.use(
      mockApi.get("/api/review-items", () => page([drafted])),
      mockApi.post("/api/review-items/{item_id}/approve", () => {
        approvals += 1;
        return makeReviewItem({ status: "approved" });
      }),
    );
    const { user } = renderWithProviders(<ReviewQueue />);
    await screen.findByText("ML Engineer");

    const row = rows()[0];
    expect(within(row).getByText("form: 2 to check")).toBeVisible();
    expect(within(row).getByRole("button", { name: "Approve" })).toBeDisabled();
    await user.keyboard("ja");
    await waitFor(() =>
      expect(
        screen.getAllByText("Teky filled in answers it wasn't sure of. Open it to check them."),
      ).toHaveLength(2),
    );
    expect(approvals).toBe(0);
  });

  it("sends an email with warnings to the drawer instead of approving it in one key", async () => {
    const { outreach } = seed();
    const blocker = "Has warnings to acknowledge. Open it to approve.";
    if (outreach.subject?.type === "outreach") outreach.subject.approval_blocker = blocker;
    let approvals = 0;
    server.use(
      mockApi.post("/api/review-items/{item_id}/approve", () => {
        approvals += 1;
        return makeReviewItem({ status: "approved" });
      }),
    );
    await renderQueue();

    const row = screen.getByText("Coffee chat?").closest("article")!;
    expect(within(row).getByText(blocker)).toBeVisible();
    expect(within(row).getByRole("button", { name: "Approve" })).toBeDisabled();
    expect(approvals).toBe(0);
  });

  it("leaves g-chords to the shell and opens the selected item with o", async () => {
    const { older, outreach } = seed();
    const { user } = renderWithProviders(
      <>
        <GoShortcuts />
        <ReviewQueue />
      </>,
    );
    await screen.findByText("Backend Engineer");

    await user.keyboard("j");
    await user.keyboard("gr");
    expect(navigation.push).toHaveBeenCalledWith("/review");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();

    await user.keyboard("o");
    expect(navigation.push).toHaveBeenLastCalledWith(`/applications/${older.subject_id}`);

    await user.keyboard("jjjo");
    expect(navigation.push).toHaveBeenLastCalledWith(`/outreach?draft=${outreach.subject_id}`);
  });

  it("ignores shortcuts while typing", async () => {
    seed();
    const { user } = renderWithProviders(
      <>
        <input aria-label="Search" />
        <ReviewQueue />
      </>,
    );
    await screen.findByText("Backend Engineer");

    await user.click(screen.getByLabelText("Search"));
    await user.keyboard("r");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("says so when an item's subject is gone", async () => {
    server.use(
      mockApi.get("/api/review-items", () =>
        page([makeReviewItem({ kind: "outreach", subject: null })]),
      ),
    );
    renderWithProviders(<ReviewQueue />);
    expect(await screen.findByText("The draft behind this item is gone.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Approve" })).toBeDisabled();
  });

  it("shows an empty state when nothing is pending", async () => {
    renderWithProviders(<ReviewQueue />);
    expect(await screen.findByText("You’re all caught up")).toBeInTheDocument();
  });
});
