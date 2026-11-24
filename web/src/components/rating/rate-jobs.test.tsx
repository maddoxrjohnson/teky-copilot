import { screen, waitFor } from "@testing-library/react";
import { HttpResponse } from "msw";
import { describe, expect, it, vi } from "vitest";

import type { NextToRate, RatingIn } from "@/lib/api/types";
import { makeRateJob } from "@/test/fixtures";
import { mockApi } from "@/test/msw";
import { renderWithProviders } from "@/test/render";
import { server } from "@/test/server";

import { RateJobs, SKIP_LIMIT } from "./rate-jobs";

function next(overrides: Partial<NextToRate>): NextToRate {
  return { job: null, band: "high", rated: 0, target: 60, ...overrides };
}

describe("RateJobs", () => {
  it("rates the job with y and shows the next one", async () => {
    const a = makeRateJob({ title: "Alpha Engineer" });
    const b = makeRateJob({ title: "Beta Engineer" });
    let rated = 0;
    const puts: { id: string; body: RatingIn }[] = [];
    server.use(
      mockApi.get("/api/ratings/next", () => next({ job: rated ? b : a, rated })),
      mockApi.put("/api/jobs/{job_id}/rating", async ({ params, request }) => {
        puts.push({ id: String(params.job_id), body: (await request.json()) as RatingIn });
        rated = 1;
        return {
          job_id: a.id,
          verdict: "yes" as const,
          reason: null,
          source: "manual" as const,
          rated_at: "2026-10-20T12:00:00Z",
        };
      }),
    );
    const { user } = renderWithProviders(<RateJobs />);

    expect(await screen.findByRole("heading", { name: "Alpha Engineer" })).toBeInTheDocument();
    expect(screen.getByText("Rated 0 of 60")).toBeInTheDocument();
    await user.keyboard("y");

    expect(await screen.findByRole("heading", { name: "Beta Engineer" })).toBeInTheDocument();
    expect(puts).toHaveLength(1);
    expect(puts[0].id).toBe(a.id);
    expect(puts[0].body.verdict).toBe("yes");
    expect(puts[0].body.reason ?? null).toBeNull();
    expect(screen.getByText("Rated 1 of 60")).toBeInTheDocument();
  });

  it("shows the whole description in a scrollable box", async () => {
    const description = "Intro. ".repeat(200) + "Duties: ship the API.";
    server.use(mockApi.get("/api/ratings/next", () => next({ job: makeRateJob({ description }) })));
    renderWithProviders(<RateJobs />);

    const box = await screen.findByRole("region", { name: "Job description" });
    expect(box).toHaveTextContent("Duties: ship the API.");
    expect(box).toHaveClass("overflow-auto");
  });

  it("wraps a long unbroken link in the description box", async () => {
    const description = "Apply here: https://example.com/track?" + "a".repeat(400);
    server.use(mockApi.get("/api/ratings/next", () => next({ job: makeRateJob({ description }) })));
    renderWithProviders(<RateJobs />);

    const box = await screen.findByRole("region", { name: "Job description" });
    expect(box).toHaveClass("break-words");
  });

  it("says when there is no description", async () => {
    server.use(
      mockApi.get("/api/ratings/next", () => next({ job: makeRateJob({ description: null }) })),
    );
    renderWithProviders(<RateJobs />);

    expect(await screen.findByText("No description")).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Job description" })).not.toBeInTheDocument();
  });

  it("sends the typed reason with the No button", async () => {
    const a = makeRateJob({ title: "Alpha Engineer" });
    const puts: RatingIn[] = [];
    server.use(
      mockApi.get("/api/ratings/next", () => next({ job: a })),
      mockApi.put("/api/jobs/{job_id}/rating", async ({ request }) => {
        puts.push((await request.json()) as RatingIn);
        return {
          job_id: a.id,
          verdict: "no" as const,
          reason: "ny too senior",
          source: "manual" as const,
          rated_at: "2026-10-20T12:00:00Z",
        };
      }),
    );
    const { user } = renderWithProviders(<RateJobs />);

    await screen.findByRole("heading", { name: "Alpha Engineer" });
    await user.type(screen.getByRole("textbox", { name: /reason/i }), "ny too senior");
    expect(puts).toHaveLength(0);
    await user.click(screen.getByRole("button", { name: "No" }));

    await waitFor(() => expect(puts).toHaveLength(1));
    expect(puts[0]).toEqual({ verdict: "no", reason: "ny too senior" });
  });

  it("skip sends at most 50 ids", async () => {
    const jobs: ReturnType<typeof makeRateJob>[] = [];
    const urls: URL[] = [];
    server.use(
      mockApi.get("/api/ratings/next", ({ request }) => {
        urls.push(new URL(request.url));
        const job = makeRateJob({ title: `Job ${jobs.length}` });
        jobs.push(job);
        return next({ job });
      }),
    );
    const { user } = renderWithProviders(<RateJobs />);

    for (let i = 0; i < SKIP_LIMIT + 5; i++) {
      await screen.findByRole("heading", { name: `Job ${i}` });
      await user.keyboard("s");
    }
    await screen.findByRole("heading", { name: `Job ${SKIP_LIMIT + 5}` });

    const sent = urls.at(-1)!.searchParams.getAll("skip");
    expect(sent).toHaveLength(SKIP_LIMIT);
    for (const old of jobs.slice(0, 5)) expect(sent).not.toContain(old.id);
    expect(sent).toContain(jobs[SKIP_LIMIT + 4].id);
  });

  it("keeps the job and the typed reason when saving fails", async () => {
    const a = makeRateJob({ title: "Alpha Engineer" });
    let calls = 0;
    server.use(
      mockApi.get("/api/ratings/next", () => {
        calls += 1;
        if (calls > 1) return HttpResponse.json({ detail: "boom" }, { status: 500 });
        return next({ job: a });
      }),
      mockApi.put("/api/jobs/{job_id}/rating", () =>
        HttpResponse.json({ detail: "boom" }, { status: 500 }),
      ),
    );
    const { user } = renderWithProviders(<RateJobs />);

    await screen.findByRole("heading", { name: "Alpha Engineer" });
    await user.type(screen.getByRole("textbox", { name: /reason/i }), "too senior");
    await user.click(screen.getByRole("button", { name: "No" }));

    expect(await screen.findByText("Couldn’t save that rating")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Alpha Engineer" })).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: /reason/i })).toHaveValue("too senior");
    expect(screen.queryByText("Couldn’t load a job to rate.")).not.toBeInTheDocument();
  });

  it("keeps the job when saving fails and the reload succeeds", async () => {
    const a = makeRateJob({ title: "Alpha Engineer" });
    server.use(
      mockApi.get("/api/ratings/next", () => next({ job: a })),
      mockApi.put("/api/jobs/{job_id}/rating", () =>
        HttpResponse.json({ detail: "boom" }, { status: 500 }),
      ),
    );
    const { user } = renderWithProviders(<RateJobs />);

    await screen.findByRole("heading", { name: "Alpha Engineer" });
    await user.type(screen.getByRole("textbox", { name: /reason/i }), "too senior");
    await user.click(screen.getByRole("button", { name: "No" }));

    // Toasts from earlier tests can still be in the DOM.
    expect((await screen.findAllByText("Couldn’t save that rating")).length).toBeGreaterThan(0);
    expect(screen.getByRole("textbox", { name: /reason/i })).toHaveValue("too senior");
    await waitFor(() => expect(screen.getByRole("button", { name: /^No/ })).toBeEnabled());
  });

  it("ignores shortcuts when focus is outside the rate card", async () => {
    const a = makeRateJob({ title: "Alpha Engineer" });
    let puts = 0;
    let gets = 0;
    server.use(
      mockApi.get("/api/ratings/next", () => {
        gets += 1;
        return next({ job: a });
      }),
      mockApi.put("/api/jobs/{job_id}/rating", () => {
        puts += 1;
        return HttpResponse.json({ detail: "boom" }, { status: 500 });
      }),
    );
    const { user } = renderWithProviders(
      <>
        <button>Elsewhere</button>
        <RateJobs />
      </>,
    );

    await screen.findByRole("heading", { name: "Alpha Engineer" });
    await user.click(screen.getByRole("button", { name: "Elsewhere" }));
    await user.keyboard("y");
    await user.keyboard("s");

    expect(puts).toBe(0);
    expect(gets).toBe(1);
    expect(screen.getByRole("heading", { name: "Alpha Engineer" })).toBeInTheDocument();
  });

  it("lists repeated reasons without duplicate keys", async () => {
    const spy = vi.spyOn(console, "error").mockImplementation(() => {});
    try {
      server.use(
        mockApi.get("/api/ratings/next", () =>
          next({ job: makeRateJob({ title: "Alpha Engineer", reasons: ["Same", "Same"] }) }),
        ),
      );
      renderWithProviders(<RateJobs />);

      await screen.findByRole("heading", { name: "Alpha Engineer" });
      expect(screen.getAllByText("Same")).toHaveLength(2);
      const keyWarnings = spy.mock.calls.filter((call) => /same key/.test(String(call[0])));
      expect(keyWarnings).toHaveLength(0);
    } finally {
      spy.mockRestore();
    }
  });

  it("says when everything is rated", async () => {
    server.use(
      mockApi.get("/api/ratings/next", () =>
        next({ job: null, band: null, rated: 60, target: 60 }),
      ),
    );
    renderWithProviders(<RateJobs />);

    expect(await screen.findByText("All rated: 60 jobs. Thanks.")).toBeInTheDocument();
  });
});
