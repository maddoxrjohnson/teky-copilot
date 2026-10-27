import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { makeAnalytics, makeBusyAnalytics } from "@/test/fixtures";
import { apiError, mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { AnalyticsView } from "./analytics-view";

function serve(data = makeBusyAnalytics()) {
  const queries: URLSearchParams[] = [];
  server.use(
    mockApi.get("/api/analytics", ({ request }) => {
      queries.push(new URL(request.url).searchParams);
      return data;
    }),
  );
  return queries;
}

describe("AnalyticsView", () => {
  it("shows KPIs, the funnel and response rates", async () => {
    serve();
    renderWithProviders(<AnalyticsView />);

    const rate = (await screen.findByText("Response rate")).closest("div")!;
    expect(rate).toHaveTextContent("40%");
    expect(rate).toHaveTextContent("4 heard back");
    expect(screen.getByText("Interviews").closest("div")).toHaveTextContent("1 offer");

    const funnel = screen.getByRole("list", { name: "Funnel" });
    const submitted = within(funnel).getByText("Submitted").closest("li")!;
    // 10 of the 12 approved went in.
    expect(submitted).toHaveTextContent("1083%");

    const platforms = screen.getByRole("list", { name: "By platform" });
    expect(within(platforms).getByText("LinkedIn").closest("li")).toHaveTextContent(
      "50%3 of 6 responded",
    );
    expect(
      within(screen.getByRole("list", { name: "By outreach kind" }))
        .getByText(/recruiter email/i)
        .closest("li"),
    ).toHaveTextContent("3 of 8 replied");
  });

  it("opens interviews by stage, each with its email", async () => {
    serve();
    const { user } = renderWithProviders(<AnalyticsView />);

    await user.click(await screen.findByRole("button", { name: "Interviews" }));

    const drawer = await screen.findByRole("dialog");
    const assessments = within(drawer).getByRole("region", { name: "Online assessment" });
    expect(assessments).toHaveTextContent("Entry Level Software Developer");
    expect(within(assessments).getByRole("link", { name: /open email/i })).toHaveAttribute(
      "href",
      "https://mail.google.com/mail/u/0/#all/19a2b3c4d5",
    );
    const unknown = within(drawer).getByRole("region", { name: "Stage not recorded" });
    expect(unknown).toHaveTextContent("Platform Engineer");
    expect(within(unknown).queryByRole("link", { name: /open email/i })).not.toBeInTheDocument();
  });

  it("opens what a funnel stage or a platform is made of", async () => {
    serve();
    const { user } = renderWithProviders(<AnalyticsView />);

    await user.click(await screen.findByRole("button", { name: "Show Submitted" }));
    let drawer = await screen.findByRole("dialog");
    expect(within(drawer).getAllByRole("listitem")).toHaveLength(3);
    expect(within(drawer).getByRole("link", { name: "Backend Engineer" })).toHaveAttribute(
      "href",
      "/applications/a3",
    );
    await user.keyboard("{Escape}");

    await user.click(screen.getByRole("button", { name: "Show Greenhouse" }));
    drawer = await screen.findByRole("dialog");
    expect(within(drawer).getByText("Submitted · Greenhouse")).toBeInTheDocument();
    expect(within(drawer).getAllByRole("listitem")).toHaveLength(1);
    // Jobs discovered aren't applications, so there's nothing to open.
    expect(screen.queryByRole("button", { name: "Show Jobs discovered" })).not.toBeInTheDocument();
  });

  it("shows a week's numbers on hover and as a table", async () => {
    serve();
    renderWithProviders(<AnalyticsView />);

    const [, second] = await screen.findAllByTestId("week-target");
    fireEvent.mouseEnter(second);
    const tooltip = screen.getByRole("tooltip");
    expect(tooltip).toHaveTextContent("Week of Oct 12, 2026");
    // Three application responses and two outreach replies.
    expect(within(tooltip).getByText("Responses").closest("p")).toHaveTextContent("5");

    const table = screen.getByRole("table");
    expect(within(table).getAllByRole("row")).toHaveLength(3);
  });

  it("asks for the chosen range", async () => {
    const queries = serve();
    const { user } = renderWithProviders(<AnalyticsView />);
    await screen.findByText("Response rate");
    const first = queries[0].get("start")!;

    await user.click(screen.getByRole("combobox", { name: "Range" }));
    await user.click(screen.getByRole("option", { name: "Last 30 days" }));

    await waitFor(() => expect(queries).toHaveLength(2));
    const days = (Date.parse(queries[1].get("start")!) - Date.parse(first)) / 86_400_000;
    expect(days).toBe(60);
  });

  it("explains an empty range", async () => {
    serve(makeAnalytics());
    renderWithProviders(<AnalyticsView />);
    expect(await screen.findByText("Nothing in this range yet")).toBeInTheDocument();
    expect(screen.queryByRole("list", { name: "Funnel" })).not.toBeInTheDocument();
  });

  it("offers a retry when loading fails", async () => {
    server.use(mockApi.get("/api/analytics", () => apiError(500, "internal_error", "boom")));
    renderWithProviders(<AnalyticsView />);
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn’t load analytics.");
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument();
  });
});
