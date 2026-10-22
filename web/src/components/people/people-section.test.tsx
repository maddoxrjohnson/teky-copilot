import { act, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { RankedContact } from "@/lib/api/types";
import { makeContact, makeEvent, makeOutreachDraft, page } from "@/test/fixtures";
import { apiError, mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { PeopleSection } from "./people-section";

vi.mock("next/navigation", () => import("@/test/navigation").then((m) => m.nextNavigationMock));

const COMPANY = "00000000-0000-4000-8000-0000000000aa";
const APP = "00000000-0000-4000-8000-0000000000bb";

function serve(contacts: () => RankedContact[]) {
  const queries: (string | null)[] = [];
  server.use(
    mockApi.get("/api/companies/{company_id}/contacts", ({ params, request }) => {
      expect(params.company_id).toBe(COMPANY);
      queries.push(new URL(request.url).searchParams.get("application_id"));
      return contacts();
    }),
  );
  return queries;
}

describe("PeopleSection", () => {
  afterEach(() => vi.useRealTimers());

  it("lists people best first with their address and links", async () => {
    const queries = serve(() => [
      makeContact({ full_name: "Marcus O'Neil", rank_reason: "university recruiter" }),
      makeContact({
        full_name: "José Álvarez",
        title: "Engineering Manager, Perception",
        kind: "hiring_manager",
        email: "jalvarez@acme.example",
        email_status: "unverified",
        linkedin_url: "https://www.linkedin.com/in/jose-example",
        source_url: null,
      }),
    ]);
    renderWithProviders(<PeopleSection companyId={COMPANY} applicationId={APP} />);

    const list = await screen.findByRole("list", { name: "People" });
    const [first, second] = within(list).getAllByRole("listitem");
    expect(first).toHaveAccessibleName("Marcus O'Neil");
    expect(first).toHaveTextContent("Recruiter");
    expect(first).toHaveTextContent("university recruiter");
    expect(within(first).getByRole("link", { name: /Source/ })).toHaveAttribute(
      "href",
      "https://acme.example/team",
    );
    expect(within(second).getByText("Hiring manager")).toBeInTheDocument();
    expect(within(second).getByText("Unverified")).toBeInTheDocument();
    const linkedin = within(second).getByRole("link", { name: /LinkedIn/ });
    expect(linkedin).toHaveAttribute("href", "https://www.linkedin.com/in/jose-example");
    expect(linkedin).toHaveAttribute("target", "_blank");
    expect(queries).toEqual([APP]);
  });

  it("sorts alumni first or shows only them, recruiters who are alums included", async () => {
    serve(() => [
      makeContact({ full_name: "Rae Recruiter" }),
      makeContact({ full_name: "Eli Engineer", kind: "engineer", alumni: true }),
      makeContact({ full_name: "Ana Alum", kind: "alumni", alumni: true }),
      makeContact({ full_name: "Bo Builder", kind: "engineer" }),
    ]);
    const { user } = renderWithProviders(<PeopleSection companyId={COMPANY} applicationId={APP} />);
    const names = () =>
      within(screen.getByRole("list", { name: "People" }))
        .getAllByRole("listitem")
        .map((item) => item.getAttribute("aria-label"));

    await screen.findByRole("list", { name: "People" });
    expect(names()).toEqual(["Rae Recruiter", "Eli Engineer", "Ana Alum", "Bo Builder"]);
    expect(
      within(screen.getByRole("listitem", { name: "Eli Engineer" })).getByText("Alum"),
    ).toBeInTheDocument();

    await user.selectOptions(screen.getByLabelText("Sort"), "Alumni first");
    expect(names()).toEqual(["Eli Engineer", "Ana Alum", "Rae Recruiter", "Bo Builder"]);
    await user.selectOptions(screen.getByLabelText("Sort"), "Name");
    expect(names()).toEqual(["Ana Alum", "Bo Builder", "Eli Engineer", "Rae Recruiter"]);

    await user.click(screen.getByRole("checkbox", { name: "Alumni only" }));
    expect(names()).toEqual(["Ana Alum", "Eli Engineer"]);
  });

  it("marks someone as an alum by hand", async () => {
    const bodies: unknown[] = [];
    const bo = makeContact({ full_name: "Bo Builder", kind: "engineer" });
    serve(() => [bo]);
    server.use(
      mockApi.patch("/api/contacts/{contact_id}", async ({ params, request }) => {
        expect(params.contact_id).toBe(bo.id);
        bodies.push(await request.json());
        return { ...bo, alumni: true };
      }),
    );
    const { user } = renderWithProviders(<PeopleSection companyId={COMPANY} applicationId={APP} />);

    await user.click(await screen.findByRole("button", { name: "Mark Bo Builder as an alum" }));

    await waitFor(() => expect(bodies).toEqual([{ alumni: true }]));
  });

  it("moves or clears the day to check in with someone", async () => {
    const bodies: unknown[] = [];
    const priya = makeContact({
      full_name: "Priya Shah",
      check_in_on: "2027-03-01",
      check_in_note: "Priya said to apply for the June 2027 session around March.",
    });
    serve(() => [priya]);
    server.use(
      mockApi.patch("/api/contacts/{contact_id}", async ({ request }) => {
        bodies.push(await request.json());
        return priya;
      }),
    );
    const { user } = renderWithProviders(<PeopleSection companyId={COMPANY} applicationId={APP} />);

    const row = await screen.findByRole("listitem", { name: "Priya Shah" });
    expect(row).toHaveTextContent("Check in on Mar 1, 2027");
    expect(row).toHaveTextContent("June 2027 session");
    expect(within(row).queryByRole("button", { name: "Move" })).not.toBeInTheDocument();
    const input = within(row).getByLabelText("Check-in date for Priya Shah");
    await user.clear(input);
    await user.type(input, "2027-02-15");
    await user.click(within(row).getByRole("button", { name: "Move" }));
    await user.click(within(row).getByRole("button", { name: "Don’t check in with Priya Shah" }));

    await waitFor(() =>
      expect(bodies).toEqual([{ check_in_on: "2027-02-15" }, { check_in_on: null }]),
    );
  });

  it("offers no check-in for someone who didn't ask for one", async () => {
    serve(() => [makeContact({ full_name: "Bo Builder" })]);
    renderWithProviders(<PeopleSection companyId={COMPANY} applicationId={APP} />);

    const row = await screen.findByRole("listitem", { name: "Bo Builder" });
    expect(row).not.toHaveTextContent("Check in");
  });

  it("finds people and refreshes once the run finishes", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let people: RankedContact[] = [];
    let runs = 0;
    const discovered: unknown[] = [];
    serve(() => people);
    server.use(
      mockApi.post(
        "/api/companies/{company_id}/contacts/discover",
        async ({ request }) => {
          discovered.push(await request.json());
          return { company_id: COMPANY, queued: true };
        },
        202,
      ),
      mockApi.get("/api/events", ({ request }) => {
        const query = new URL(request.url).searchParams;
        expect(query.get("kind")).toBe("contacts_discovered");
        expect(query.get("newest_first")).toBe("true");
        return page(
          Array.from({ length: runs }, () =>
            makeEvent({
              entity_type: "company",
              entity_id: COMPANY,
              kind: "contacts_discovered",
              payload: { created: 1 },
            }),
          ),
        );
      }),
    );
    const { user } = renderWithProviders(<PeopleSection companyId={COMPANY} applicationId={APP} />);
    expect(await screen.findByText("No one found yet.")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Find people" }));

    expect(await screen.findByRole("button", { name: "Finding people…" })).toBeDisabled();
    expect(discovered).toEqual([{ application_id: APP }]);
    people = [makeContact({ full_name: "Priya Raman" })];
    runs = 1;
    await act(() => vi.advanceTimersByTimeAsync(3_000));

    expect(await screen.findByText("Priya Raman")).toBeInTheDocument();
    expect(await screen.findByText("Found 1 new person")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Find people" })).toBeEnabled();
  });

  it("offers only the kinds of message that can reach the person", async () => {
    serve(() => [makeContact({ full_name: "Priya Raman", linkedin_url: null })]);
    const { user } = renderWithProviders(<PeopleSection companyId={COMPANY} applicationId={APP} />);

    await user.click(await screen.findByRole("button", { name: "Draft message" }));
    const dialog = await screen.findByRole("dialog", { name: "Draft a message to Priya Raman" });
    const note = within(dialog).getByRole("option", { name: /Connection note/i });
    expect(note).toBeDisabled();
    expect(note).toHaveTextContent("no LinkedIn profile");
    expect(within(dialog).getByRole("option", { name: /recruiter/i })).toBeEnabled();
  });

  it("drafts the chosen kind of message and shows where it went", async () => {
    const contact = makeContact({
      full_name: "Priya Raman",
      linkedin_url: "https://www.linkedin.com/in/priya-example",
    });
    const posted: unknown[] = [];
    serve(() => [contact]);
    let drafts = page([] as ReturnType<typeof makeOutreachDraft>[]);
    server.use(
      mockApi.post(
        "/api/applications/{application_id}/outreach/draft",
        async ({ params, request }) => {
          expect(params.application_id).toBe(APP);
          posted.push(await request.json());
          const draft = makeOutreachDraft({
            contact_id: contact.id,
            application_id: APP,
            channel: "linkedin",
            kind: "linkedin_connection_note",
            status: "pending_review",
          });
          drafts = page([draft]);
          return draft;
        },
        201,
      ),
      mockApi.get("/api/outreach-drafts", ({ request }) => {
        expect(new URL(request.url).searchParams.get("application_id")).toBe(APP);
        return drafts;
      }),
    );
    const { user } = renderWithProviders(<PeopleSection companyId={COMPANY} applicationId={APP} />);

    await user.click(await screen.findByRole("button", { name: "Draft message" }));
    const dialog = await screen.findByRole("dialog", { name: "Draft a message to Priya Raman" });
    const kind = within(dialog).getByLabelText("Kind of message");
    // A recruiter with an address gets an email by default.
    expect(kind).toHaveValue("recruiter_email");
    await user.selectOptions(kind, "linkedin_connection_note");
    await user.click(within(dialog).getByRole("button", { name: "Draft" }));

    expect(await screen.findByText("Draft ready for review")).toBeInTheDocument();
    expect(posted).toEqual([{ contact_id: contact.id, kind: "linkedin_connection_note" }]);
    const row = screen.getByRole("listitem", { name: "Priya Raman" });
    await waitFor(() => expect(row).toHaveTextContent("Pending review"));
  });

  it("won't offer email to someone without a usable address", async () => {
    serve(() => [makeContact({ full_name: "Kim Nguyen", email: null, kind: "alumni" })]);
    const { user } = renderWithProviders(<PeopleSection companyId={COMPANY} applicationId={APP} />);

    await user.click(await screen.findByRole("button", { name: "Draft message" }));
    const kind = await screen.findByLabelText("Kind of message");

    expect(kind).toHaveValue("linkedin_connection_note");
    expect(within(kind).getByRole("option", { name: /Email to an alum/ })).toBeDisabled();
  });

  it("says why a draft couldn't be written", async () => {
    serve(() => [makeContact()]);
    server.use(
      mockApi.post("/api/applications/{application_id}/outreach/draft", () =>
        apiError(409, "cannot_draft", "priya@acme.example is marked invalid"),
      ),
    );
    const { user } = renderWithProviders(<PeopleSection companyId={COMPANY} applicationId={APP} />);

    await user.click(await screen.findByRole("button", { name: "Draft message" }));
    await user.click(await screen.findByRole("button", { name: "Draft" }));

    expect(await screen.findByText("priya@acme.example is marked invalid")).toBeInTheDocument();
  });
});
