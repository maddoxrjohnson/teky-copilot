import { render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { diffResume, unreadableFacts } from "@/lib/resume-diff";
import { makeEvent, makeMasterResume, makeTailoredSnapshot } from "@/test/fixtures";

import { ResumeDiff } from "./resume-diff";

const master = makeMasterResume({
  experience: [
    {
      id: "exp-acme",
      org: "Acme",
      role: "Software Engineer Intern",
      location: null,
      start: "May 2025",
      end: "Aug 2025",
      bullets: [
        { id: "acme-latency", text: "Cut p99 latency by 40% with `EXPLAIN`", tags: [] },
        { id: "acme-oncall", text: "Ran the on-call rotation", tags: [] },
        { id: "acme-docs", text: "Wrote the onboarding docs", tags: [] },
      ],
    },
    {
      id: "exp-cafe",
      org: "Corner Cafe",
      role: "Barista",
      location: null,
      start: "2022",
      end: "2023",
      bullets: [{ id: "cafe-latte", text: "Made 200 lattes a day", tags: [] }],
    },
  ],
  projects: [
    {
      id: "proj-teky",
      name: "Teky",
      tech: ["Python", "Next.js"],
      link: null,
      start: null,
      end: null,
      section: "Projects",
      bullets: [
        { id: "teky-agent", text: "Built a job search agent", tags: [] },
        { id: "teky-pdf", text: "Compiled resumes with `tectonic`", tags: [] },
      ],
    },
  ],
  extras: {
    Leadership: [{ id: "lead-chess", text: "President, Chess Club", tags: [] }],
  },
});

// Tailoring ranked the project above the internship, rewrote one bullet, had one rewrite
// rejected, and the one-page fit cut a project bullet, the whole cafe job and the leadership
// section.
const bullets = [
  {
    entry_id: "proj-teky",
    fact_id: "teky-agent",
    text: "Built an autonomous job search agent in Python",
    fact_text: "Built a job search agent",
    rewritten: true,
    fallback_reason: null,
  },
  {
    entry_id: "exp-acme",
    fact_id: "acme-oncall",
    text: "Ran the on-call rotation",
    fact_text: "Ran the on-call rotation",
    rewritten: false,
    fallback_reason: "unsupported: ownership: the fact doesn't say they led it",
  },
  {
    entry_id: "exp-acme",
    fact_id: "acme-latency",
    text: "Cut p99 latency by 40% with `EXPLAIN`",
    fact_text: "Cut p99 latency by 40% with `EXPLAIN`",
    rewritten: false,
    fallback_reason: null,
  },
];
const snapshot = makeTailoredSnapshot({
  resume: {
    job_id: null,
    skills: {},
    relevance: {},
    entries: [
      { entry_id: "proj-teky", bullets: [bullets[0]] },
      { entry_id: "exp-acme", bullets: [bullets[1], bullets[2]] },
    ],
  },
  bullets,
  dropped_fact_ids: ["teky-pdf", "cafe-latte", "lead-chess"],
  dropped_entry_ids: ["exp-cafe"],
  dropped_sections: ["Leadership"],
});

describe("diffResume", () => {
  it("keeps tailoring's order and sorts out what changed", () => {
    const diff = diffResume(master, snapshot, new Set(["acme-latency"]));

    expect(diff.entries.map((e) => e.id)).toEqual(["proj-teky", "exp-acme"]);
    expect(diff.entries[1].bullets.map((b) => [b.factId, b.change, b.unreadable])).toEqual([
      ["acme-oncall", "fallback", false],
      ["acme-latency", "kept", true],
    ]);
    expect(diff.entries[0].bullets[0]).toMatchObject({
      change: "rewritten",
      text: "Built an autonomous job search agent in Python",
      original: "Built a job search agent",
    });
    expect(diff.dropped).toEqual([
      {
        id: "exp-cafe",
        title: "Barista, Corner Cafe",
        subtitle: "2022 – 2023",
        kind: "entry",
        whole: true,
        facts: [{ id: "cafe-latte", text: "Made 200 lattes a day" }],
      },
      {
        id: "proj-teky",
        title: "Teky",
        subtitle: "Python, Next.js",
        kind: "entry",
        whole: false,
        facts: [{ id: "teky-pdf", text: "Compiled resumes with `tectonic`" }],
      },
      {
        id: "extras:Leadership",
        title: "Leadership",
        subtitle: "",
        kind: "section",
        whole: true,
        facts: [{ id: "lead-chess", text: "President, Chess Club" }],
      },
    ]);
    expect(diff.droppedSections).toEqual(["Leadership"]);
  });

  it("falls back to ids for entries the master no longer has", () => {
    const diff = diffResume(
      makeMasterResume({ experience: [], projects: [] }),
      makeTailoredSnapshot({ dropped_fact_ids: ["gone-fact"] }),
    );
    expect(diff.entries[0].title).toBe("exp-acme");
    expect(diff.dropped[0].facts).toEqual([{ id: "gone-fact", text: "gone-fact" }]);
  });
});

describe("unreadableFacts", () => {
  it("reads the latest report for this version only", () => {
    const events = [
      makeEvent({ kind: "created" }),
      makeEvent({
        kind: "resume_tailored",
        payload: { resume_version_id: "v1", missing_from_pdf: ["old"] },
      }),
      makeEvent({
        kind: "resume_tailored",
        payload: { resume_version_id: "v1", missing_from_pdf: ["acme-latency", 7] },
      }),
      makeEvent({
        kind: "resume_tailored",
        payload: { resume_version_id: "v2", missing_from_pdf: ["other"] },
      }),
    ];
    expect(unreadableFacts(events, "v1")).toEqual(new Set(["acme-latency"]));
    expect(unreadableFacts(events, "v3")).toEqual(new Set());
  });
});

describe("ResumeDiff", () => {
  it("shows rewrites side by side, fallbacks with their reason, and cuts", () => {
    render(<ResumeDiff diff={diffResume(master, snapshot, new Set(["acme-latency"]))} />);

    const agent = screen.getByText("Rewritten").closest("li")!;
    expect(within(agent).getByText("Original").nextElementSibling).toHaveTextContent(
      "Built a job search agent",
    );
    expect(within(agent).getByText("On the page").nextElementSibling).toHaveTextContent(
      "Built an autonomous job search agent in Python",
    );
    expect([...agent.querySelectorAll("ins")].map((node) => node.textContent?.trim())).toEqual([
      "an autonomous",
      "in Python",
    ]);
    expect([...agent.querySelectorAll("del")].map((node) => node.textContent?.trim())).toEqual([
      "a",
    ]);

    const oncall = screen.getByText("Ran the on-call rotation").closest("li")!;
    expect(oncall).toHaveAttribute("data-change", "fallback");
    expect(within(oncall).getByText("Fallback")).toBeInTheDocument();
    expect(within(oncall).getByText(/ownership: the fact doesn't say they led it/)).toBeVisible();

    const latency = screen.getByText("EXPLAIN").closest("li")!;
    expect(latency).toHaveTextContent("Cut p99 latency by 40% with EXPLAIN");
    expect(screen.getByText("EXPLAIN").tagName).toBe("CODE");
    expect(within(latency).getByText("Not readable in PDF")).toBeInTheDocument();

    const cut = screen.getByRole("region", { name: "Cut to fit one page" });
    expect(within(cut).getByText("tectonic").closest("li")).toHaveAttribute("data-change", "cut");
    expect(within(cut).getByText("Whole entry cut")).toBeInTheDocument();
    expect(within(cut).getByText("Whole section cut")).toBeInTheDocument();
    expect(within(cut).getByText("Whole sections left off: Leadership")).toBeInTheDocument();
    expect(within(cut).getByText("President, Chess Club").closest("li")).toHaveAttribute(
      "data-change",
      "cut",
    );

    const summary = screen.getByRole("list", { name: "Summary of changes" });
    expect(summary).toHaveTextContent("1 kept as written");
    expect(summary).toHaveTextContent("1 rewritten");
    expect(summary).toHaveTextContent("1 fell back to the original");
    expect(summary).toHaveTextContent("3 cut to fit one page");
  });

  it("diffs rewrites without the backticks", () => {
    const rewrite = {
      entry_id: "exp-acme",
      fact_id: "acme-latency",
      text: "Cut p99 latency 40% using `EXPLAIN`",
      fact_text: "Cut p99 latency by 40% with `EXPLAIN`",
      rewritten: true,
      fallback_reason: null,
    };
    const diff = diffResume(master, makeTailoredSnapshot({ bullets: [rewrite] }));
    render(<ResumeDiff diff={diff} />);

    const item = screen.getByText("Rewritten").closest("li")!;
    expect(item).not.toHaveTextContent("`");
    expect([...item.querySelectorAll("ins")].map((node) => node.textContent?.trim())).toEqual([
      "using",
    ]);
  });

  it("leaves out the cut section when nothing was cut", () => {
    render(<ResumeDiff diff={diffResume(makeMasterResume(), makeTailoredSnapshot())} />);
    expect(screen.queryByRole("region", { name: "Cut to fit one page" })).not.toBeInTheDocument();
  });
});
