import { screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import type { WatchedCompany } from "@/lib/api/types";
import { mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { Watchlist } from "./watchlist";

const NOW = "2026-10-20T12:00:00Z";

function row(overrides: Partial<WatchedCompany> = {}): WatchedCompany {
  return {
    company_id: "00000000-0000-4000-8000-00000000aaaa",
    name: "Acme Robotics",
    ats_provider: "greenhouse",
    ats_slug: "acmerobotics",
    watched: true,
    watch_source: "discovered",
    board_polled_at: NOW,
    board_poll_error: null,
    open_jobs: 3,
    ...overrides,
  };
}

function page(items: WatchedCompany[]) {
  return { items, total: items.length, limit: 200, offset: 0 };
}

describe("Watchlist", () => {
  it("shows each company with its board, open jobs and poll error", async () => {
    server.use(
      mockApi.get("/api/watchlist", () =>
        page([
          row(),
          row({
            company_id: "b",
            name: "Quiet Hollow Farms",
            ats_provider: null,
            ats_slug: null,
            board_polled_at: null,
            open_jobs: 0,
          }),
          row({
            company_id: "c",
            name: "Globex Corp",
            ats_provider: "lever",
            ats_slug: "globex",
            board_poll_error: "HTTP 404",
            watched: false,
            watch_source: "user",
          }),
        ]),
      ),
    );
    renderWithProviders(<Watchlist />);

    const list = await screen.findByRole("list", { name: "Watched companies" });
    const [acme, farms, globex] = Array.from(list.querySelectorAll("li"));
    expect(acme).toHaveTextContent("Acme Robotics");
    expect(acme).toHaveTextContent("greenhouse · acmerobotics");
    expect(acme).toHaveTextContent("3 open jobs");
    expect(acme).not.toHaveTextContent("Last poll failed");
    expect(farms).toHaveTextContent("no board found");
    expect(farms).toHaveTextContent("not polled yet");
    expect(globex).toHaveTextContent("Last poll failed: HTTP 404");
    expect(globex).toHaveTextContent("Off");
    expect(screen.getByRole("button", { name: "Watch Globex Corp" })).toBeInTheDocument();
  });

  it("says so when nothing is watched", async () => {
    server.use(mockApi.get("/api/watchlist", () => page([])));
    renderWithProviders(<Watchlist />);

    expect(await screen.findByText("No company is being watched yet.")).toBeInTheDocument();
  });

  it("adds a company by name, or by URL when the text has a scheme", async () => {
    const sent: unknown[] = [];
    server.use(
      mockApi.get("/api/watchlist", () => page([])),
      mockApi.post("/api/watchlist", async ({ request }) => {
        sent.push(await request.json());
        return row();
      }),
    );
    const { user } = renderWithProviders(<Watchlist />);
    await screen.findByText("No company is being watched yet.");
    const field = screen.getByLabelText("Company name or careers page URL");

    await user.type(field, "Acme Robotics");
    await user.click(screen.getByRole("button", { name: "Add company" }));
    await screen.findByDisplayValue("");
    // Starts like a scheme but is a name.
    await user.type(field, "HTTPie");
    await user.click(screen.getByRole("button", { name: "Add company" }));
    await screen.findByDisplayValue("");
    await user.type(field, "https://acme.example/careers");
    await user.click(screen.getByRole("button", { name: "Add company" }));

    await screen.findByDisplayValue("");
    expect(sent).toEqual([
      { name: "Acme Robotics" },
      { name: "HTTPie" },
      { careers_url: "https://acme.example/careers" },
    ]);
  });

  it("turns watching off and on with a PATCH", async () => {
    let current = row();
    const patches: unknown[] = [];
    server.use(
      mockApi.get("/api/watchlist", () => page([current])),
      mockApi.patch("/api/watchlist/{company_id}", async ({ request, params }) => {
        const body = (await request.json()) as { watched: boolean };
        patches.push({ id: params.company_id, ...body });
        current = row({ watched: body.watched, watch_source: "user" });
        return current;
      }),
    );
    const { user } = renderWithProviders(<Watchlist />);

    await user.click(await screen.findByRole("button", { name: "Stop watching Acme Robotics" }));
    await user.click(await screen.findByRole("button", { name: "Watch Acme Robotics" }));

    await screen.findByRole("button", { name: "Stop watching Acme Robotics" });
    expect(patches).toEqual([
      { id: current.company_id, watched: false },
      { id: current.company_id, watched: true },
    ]);
  });
});
